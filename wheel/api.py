"""JSON payload assembly for the dashboard.

Filtering rebuilds the cycles from the filtered transaction slice rather than
post-filtering finished cycles.  That costs a few milliseconds and buys the
guarantee the dataviz brief asks for: every stat, chart and table on the page is
derived from the same slice, so the numbers always agree with each other.
"""

from __future__ import annotations

import math
import os
import re
import statistics
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Sequence

from wheel import assignment as assignment_mod
from wheel import benchmark as bm
from wheel import ccexit
from wheel import creditspreads
from wheel import cspentry
from wheel import cashflow as cf
from wheel import expiration as expiration_mod
from wheel import marketdata
from wheel import pnlhistory
from wheel import pricezones
from wheel import supportrisk
from wheel import profittarget
from wheel import workflow as workflow_mod
from wheel.engine import (
    CLOSED,
    COVERED_CALL,
    CSP,
    FROM_PRE_HISTORY,
    FROM_PURCHASE,
    FROM_PUT_ASSIGNMENT,
    LONG,
    SHORT,
    Cycle,
    OptionLeg,
    WheelEngine,
    build_cycles,
)
from wheel.fileio import peek_text
from wheel.insights import portfolio_insights, wheel_insights
from wheel.optionsmath import black_scholes_greeks, intrinsic_value_per_share
from wheel.metrics import (
    capital_timeline,
    cycle_metrics,
    DividendAllocation,
    SPLIT_BY_EX_DATE,
    dividend_allocations_by_cycle,
    dividends_by_cycle,
    leg_rows,
    lot_option_credit,
    net_adjusted_cost_basis,
    OPTION_BOOK_NAMES,
    option_books,
    periodic_pl_series,
    PortfolioMetrics,
    portfolio_capital_series,
    portfolio_metrics,
    realized_pl_series,
    roll_chains,
    ticker_summary,
    day_intervals_from_iso,
    weekly_ppd_series,
    wheel_cash_flow_events,
    wheel_open_intervals,
    wheel_state_breakdown,
    wheel_terminal_value,
    WHEEL_BOOK,
)
from wheel.parser import (
    ASSIGNED,
    BTC,
    BTO,
    BUY_STOCK,
    EXPIRED,
    OPTION_ACTIONS,
    OPTION_MULTIPLIER,
    SELL_STOCK,
    STC,
    STO,
    TRADE_ACTIONS,
    MergeReport,
    ParseReport,
    Transaction,
    company_name_from_description,
    parse_exports,
)
from wheel.paths import DISCOVERY_DIRS
from wheel.positions import (
    EQUITY,
    OPTION,
    discover_position_snapshots,
    latest_snapshot,
    latest_snapshot_per_account,
    load_snapshots,
)
from wheel.reference import (
    load_earnings,
    load_fundamentals,
    sector_is_fund,
    sector_is_leveraged_etf,
    sector_of,
)

EXPORT_DIRS = DISCOVERY_DIRS


# --------------------------------------------------------------------------
# CSP-candidate recommender: 0-5 stars synthesised from this ticker's past
# wheels plus its current market shape, then nudged by earnings timing and
# how concentrated the book already is in its sector. All of the numbers
# below are deliberately soft -- a heuristic to rank names, not a model.
# --------------------------------------------------------------------------

# Weights sum to 1.0; each component is scored 0..1, the weighted sum x5 is
# the base star count before the earnings / sector modifiers.
CSP_STAR_WEIGHTS = {
    "roc": 0.22,  # annualized wheel ROC (how the wheel actually returned)
    "monthly_premium": 0.16,  # gross premium / collateral per 30d (premium richness)
    "ppd_yield": 0.10,  # annualized blended PPD on capital (kept-premium efficiency)
    "profit": 0.09,  # total realized $ banked on this ticker, saturating
    "win_rate": 0.15,  # share of past legs that won
    "consistency": 0.09,  # how many wheels of evidence there is
    "recency": 0.07,  # how long ago the last wheel wrapped
    "volatility": 0.08,  # realized vol now -- enough IV to sell, not a casino
    "price_position": 0.04,  # where price sits in its 1y range -- not a falling knife
}


def _sat(value: float | None, scale: float) -> float:
    """Saturating 0..1 curve: ``1 - exp(-value/scale)`` (~0.63 at value==scale)."""
    if value is None or value <= 0:
        return 0.0
    return 1.0 - math.exp(-value / scale)


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _vol_fit_score(vol_annual_pct: float | None) -> float:
    """Tent curve: too calm = thin premium, sweet spot ~30-55% annualized,
    then a decline into "this is a gamble" past ~90%."""
    if vol_annual_pct is None:
        return 0.4
    v = vol_annual_pct
    if v <= 12:
        return 0.15
    if v <= 30:
        return 0.15 + (v - 12) / 18 * 0.75
    if v <= 55:
        return 0.90
    if v <= 90:
        return 0.90 - (v - 55) / 35 * 0.70
    return 0.15


def _price_position_score(pos: float | None) -> float:
    """Favor the middle-to-upper part of the 1y range; dock a falling knife
    (bottom ~15%) and shave a little right at the highs."""
    if pos is None:
        return 0.5
    if pos < 0.15:
        return 0.25
    if pos < 0.30:
        return 0.25 + (pos - 0.15) / 0.15 * 0.55
    if pos <= 0.85:
        return 0.85
    return 0.85 - (pos - 0.85) / 0.15 * 0.35


def _earnings_modifier(days_to_earnings: int | None) -> tuple[float, str]:
    """Star adjustment for where the next earnings print falls. Inside a week
    is a real penalty (gap risk, no time to react); ~2-4 weeks out is a bonus
    -- fat IV to sell, and it clears before a typical 30-45 DTE put expires."""
    d = days_to_earnings
    if d is None or d < 0:
        return 0.0, "no earnings date on file"
    if d <= 7:
        return -1.8, f"earnings in {d} days: the stock can jump overnight, no time to react"
    if d <= 14:
        return -0.3, f"earnings in {d} days: a little close for comfort"
    if d <= 28:
        return 0.5, (
            f"earnings in {d} days: options sell for more before a report, and it is past "
            f"before a put sold 30 to 45 days out expires"
        )
    if d <= 45:
        return 0.2, f"earnings in {d} days"
    return 0.0, f"earnings in {d} days: too far away to matter here"


def _sector_modifier(current_weight: float | None, sector: str | None) -> tuple[float, str]:
    """Reward a sector the book has little/none of; penalize piling into one
    that is already a big share of committed capital."""
    if not sector:
        return 0.0, "sector unknown"
    w = current_weight or 0.0
    if w <= 0.02:
        return 0.5, f"{sector}: nothing here yet, so it spreads the risk wider"
    if w < 0.15:
        return 0.2, f"{sector}: lightly held, {w * 100:.0f}% of the money you have committed"
    if w < 0.30:
        return 0.0, f"{sector}: {w * 100:.0f}% of the money you have committed"
    if w < 0.45:
        return -0.3, (
            f"{sector}: already {w * 100:.0f}% of the money you have committed, piling more "
            f"into one place"
        )
    return -0.6, (
        f"{sector}: already {w * 100:.0f}% of the money you have committed, heavily piled "
        f"into one place"
    )


def csp_star_score(
    comp: dict[str, Any],
    sector_current_weight: float | None,
    days_to_earnings: int | None,
) -> dict[str, Any]:
    """Turn a ticker's aggregated signals into a 0-5 star rating plus a full
    breakdown (every sub-score and modifier) for the tooltip. Pure -- the
    Combined view calls it again on re-aggregated inputs.
    """
    scores = {
        "roc": _sat(comp.get("roc_pct"), 35.0),
        "monthly_premium": _sat(comp.get("monthly_premium_pct"), 2.5),
        "ppd_yield": _sat(comp.get("ppd_yield_pct"), 25.0),
        "profit": _sat(comp.get("net_realized_pl"), 6000.0),
        "win_rate": (
            _clamp01((comp["win_rate"] - 0.4) / 0.6) if comp.get("win_rate") is not None else 0.4
        ),
        "consistency": _sat(comp.get("wheels", 0), 3.0),
        "recency": (
            math.exp(-comp["days_since_last_wheel"] / 400.0)
            if comp.get("days_since_last_wheel") is not None
            else 0.5
        ),
        "volatility": _vol_fit_score(comp.get("vol_annual_pct")),
        "price_position": _price_position_score(comp.get("price_position")),
    }
    base01 = sum(CSP_STAR_WEIGHTS[key] * scores[key] for key in CSP_STAR_WEIGHTS)
    base_stars = base01 * 5.0

    earn_mod, earn_note = _earnings_modifier(days_to_earnings)
    sector_mod, sector_note = _sector_modifier(sector_current_weight, comp.get("sector"))

    raw_stars = max(0.0, min(5.0, base_stars + earn_mod + sector_mod))
    # Whole stars, 0-5: the absolute score rounded, and exactly what every
    # table displays. It depends on this ticker's own inputs and its sector's
    # weight in the book only, never on which other tickers are listed, so
    # adding or dropping a candidate can't move another one's stars. Ordering
    # within a star level reads the finer `raw_stars`.
    stars = int(round(raw_stars))

    return {
        "stars": stars,
        "raw_stars": round(raw_stars, 3),
        "base_stars": round(base_stars, 2),
        "components": {
            key: {"score": round(scores[key], 3), "weight": CSP_STAR_WEIGHTS[key]}
            for key in CSP_STAR_WEIGHTS
        },
        "modifiers": {
            "earnings": {"stars": earn_mod, "note": earn_note},
            "sector": {"stars": round(sector_mod, 2), "note": sector_note},
        },
        "values": {
            "roc_pct": comp.get("roc_pct"),
            "monthly_premium_pct": comp.get("monthly_premium_pct"),
            "ppd_yield_pct": comp.get("ppd_yield_pct"),
            "net_realized_pl": comp.get("net_realized_pl"),
            "win_rate": comp.get("win_rate"),
            "wheels": comp.get("wheels"),
            "days_since_last_wheel": comp.get("days_since_last_wheel"),
            "vol_annual_pct": comp.get("vol_annual_pct"),
            "price_position": comp.get("price_position"),
        },
    }


def sector_exposure(wheels: Sequence[dict[str, Any]]) -> dict[str, float]:
    """``{sector: share of currently-committed capital}`` from the open wheels,
    for the CSP recommender's diversification nudge. Unknown-sector capital is
    bucketed under ``"Unknown"`` so the shares still sum to 1."""
    by_sector: dict[str, float] = {}
    total = 0.0
    for wheel in wheels:
        capital = wheel.get("capital_committed_now") or 0.0
        if capital <= 0:
            continue
        key = sector_of(wheel["underlying"]) or "Unknown"
        by_sector[key] = by_sector.get(key, 0.0) + capital
        total += capital
    return {key: value / total for key, value in by_sector.items()} if total else {}


# One ticker's raw past-wheel totals, the only input the candidate signals
# are computed from. Kept as sums (never as already-averaged rates) so totals
# from several accounts merge exactly: ``merge_csp_history`` adds them and
# ``csp_candidate_signals`` derives every rate the same way for one account
# or many.
_CSP_HISTORY_SUMS = (
    "net_realized_pl", "wheels", "roc_sum", "roc_n", "gross_premium", "option_pl",
    "avg_collateral", "days", "wins", "losses",
)


def _empty_csp_history() -> dict[str, Any]:
    return {
        "net_realized_pl": 0.0,
        "wheels": 0,
        "roc_sum": 0.0,
        "roc_n": 0,
        "gross_premium": 0.0,
        "option_pl": 0.0,
        "avg_collateral": 0.0,
        "days": 0,
        "wins": 0,
        "losses": 0,
        "last_dt": None,
    }


def aggregate_csp_history(wheels: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """``{TICKER: raw totals}`` over every wheel on each ticker, profitable
    or not. Full wheels *and* bare option cycles (a CSP sold and closed,
    never assigned) count -- a put that had to be bought back at a loss is
    exactly the history that should drag a ticker's rating down. Pure
    buy-and-hold stock cycles (no premium either way) don't. ``wheels`` (and
    the consistency sub-score) counts only true wheels, so tacking on a
    losing CSP can't *raise* the score via consistency."""
    by_ticker: dict[str, dict[str, Any]] = {}
    for wheel in wheels:
        is_wheel = bool(wheel.get("is_wheel"))
        has_options = bool(wheel.get("gross_premium_received") or wheel.get("option_realized_pl"))
        if not is_wheel and not has_options:
            continue
        agg = by_ticker.setdefault(wheel["underlying"], _empty_csp_history())
        agg["net_realized_pl"] += wheel.get("net_realized_pl") or 0.0
        if is_wheel:
            agg["wheels"] += 1
        roc = wheel.get("annualized_wheel_roc_pct")
        if roc is not None:
            agg["roc_sum"] += roc
            agg["roc_n"] += 1
        agg["gross_premium"] += wheel.get("gross_premium_received") or 0.0
        agg["option_pl"] += wheel.get("option_realized_pl") or 0.0
        agg["avg_collateral"] += wheel.get("avg_collateral") or 0.0
        agg["days"] += wheel.get("days_active") or 0
        agg["wins"] += wheel.get("wins") or 0
        agg["losses"] += wheel.get("losses") or 0
        edge = wheel.get("end_date") or wheel.get("start_date")
        if edge and (agg["last_dt"] is None or edge > agg["last_dt"]):
            agg["last_dt"] = edge
    return by_ticker


def merge_csp_history(histories: Sequence[dict[str, dict[str, Any]] | None]) -> dict[str, dict[str, Any]]:
    """Several accounts' ``aggregate_csp_history`` results added per ticker
    (sums summed, the latest wheel date kept), losing accounts included."""
    merged: dict[str, dict[str, Any]] = {}
    for history in histories:
        for ticker, agg in (history or {}).items():
            into = merged.setdefault(ticker, _empty_csp_history())
            for key in _CSP_HISTORY_SUMS:
                into[key] += agg.get(key) or 0
            edge = agg.get("last_dt")
            if edge and (into["last_dt"] is None or edge > into["last_dt"]):
                into["last_dt"] = edge
    return merged


def is_csp_history_winner(agg: dict[str, Any]) -> bool:
    """Wheeled at least once (one true wheel) and net-positive once every
    option cycle on the ticker is counted."""
    return agg["wheels"] >= 1 and agg["net_realized_pl"] > 0


def csp_candidate_signals(agg: dict[str, Any], today: date) -> dict[str, Any]:
    """The rate signals behind a candidate's stars, from its raw totals."""
    avg_collateral, days = agg["avg_collateral"], agg["days"]
    ppd = agg["option_pl"] / days if days else None
    decided = agg["wins"] + agg["losses"]
    return {
        "avg_roc": round(agg["roc_sum"] / agg["roc_n"], 2) if agg["roc_n"] else None,
        "monthly_premium_pct": (
            round(100.0 * agg["gross_premium"] / avg_collateral * (30.0 / max(days, 1)), 2)
            if avg_collateral > 1e-9
            else None
        ),
        "ppd": ppd,
        "ppd_yield_pct": (
            round(365.0 * ppd / avg_collateral * 100.0, 2) if avg_collateral > 1e-9 and ppd is not None else None
        ),
        "win_rate": agg["wins"] / decided if decided > 0 else None,
        "days_since": max((today - date.fromisoformat(agg["last_dt"])).days, 0) if agg["last_dt"] else None,
    }


def csp_candidate_row(
    ticker: str, agg: dict[str, Any], facts: dict[str, Any], sector_weight: float, today: date
) -> dict[str, Any]:
    """One CSP-candidates row: the ticker's raw history ``agg``, its ticker
    facts (``name``, ``last_close``, ``sector``, ``earnings_date``,
    ``days_to_earnings``, ``vol_annual_pct``, ``price_position``,
    ``vetting``) and the book's current weight in its sector. The one place
    a row is built, for a single account and for a merged view alike."""
    signals = csp_candidate_signals(agg, today)
    comp = {
        "roc_pct": signals["avg_roc"],
        "monthly_premium_pct": signals["monthly_premium_pct"],
        "ppd_yield_pct": signals["ppd_yield_pct"],
        "net_realized_pl": agg["net_realized_pl"],
        "win_rate": signals["win_rate"],
        "wheels": agg["wheels"],
        "days_since_last_wheel": signals["days_since"],
        "vol_annual_pct": facts.get("vol_annual_pct"),
        "price_position": facts.get("price_position"),
        "sector": facts.get("sector"),
    }
    scored = csp_star_score(comp, sector_weight, facts.get("days_to_earnings"))
    win_rate = signals["win_rate"]
    return {
        "underlying": ticker,
        "name": facts.get("name"),
        "wheels": agg["wheels"],
        "net_realized_pl": _money(agg["net_realized_pl"]),
        "avg_annualized_roc_pct": signals["avg_roc"],
        "monthly_premium_pct": signals["monthly_premium_pct"],
        "ppd": _money(signals["ppd"]),
        "last_close": facts.get("last_close"),
        "sector": facts.get("sector"),
        "earnings_date": facts.get("earnings_date"),
        "days_to_earnings": facts.get("days_to_earnings"),
        "stars": scored["stars"],
        "star_breakdown": scored,
        "vetting": facts.get("vetting"),
        "roc_pct": signals["avg_roc"],
        "ppd_yield_pct": signals["ppd_yield_pct"],
        "win_rate": round(win_rate, 4) if win_rate is not None else None,
        "wins": agg["wins"],
        "losses": agg["losses"],
        "days_since_last_wheel": signals["days_since"],
        "vol_annual_pct": facts.get("vol_annual_pct"),
        "price_position": facts.get("price_position"),
    }


# --------------------------------------------------------------------------
# CSP-candidate eligibility -- keep the list to names that are actually
# reasonable to write a cash-secured put on. Cap / volume come from the
# hand-maintained data/fundamentals.json (see wheel/reference.py); when a
# figure is missing the row still shows, flagged "unvetted", never hidden.
# --------------------------------------------------------------------------

CSP_PRICE_MIN = 10.0
CSP_PRICE_MAX = 350.0
CSP_MIN_MARKET_CAP_B = 1.0
CSP_MIN_AVG_VOL_M = 1.0
# Security types that can't be wheeled like a stock. Plain ``etf`` is *not*
# here -- ordinary ETFs (index, sector, commodity) are allowed; leveraged /
# inverse ETFs and closed-end / mutual funds are not.
_EXCLUDED_TYPES = {
    "leveraged_etf", "inverse_etf", "fund", "mutual_fund", "closed_end_fund",
    "cef", "mlp", "lp", "note", "etn",
}
_LP_IN_NAME = re.compile(r"\bL\.?\s?P\.?\b", re.IGNORECASE)


def _csp_ticker_verdict(
    ticker: str, name: str | None, last_price: float | None, fund: dict | None
) -> tuple[str | None, list[str]]:
    """``(exclude_reason, unvetted_notes)`` for one candidate ticker.

    A non-``None`` reason drops the row outright: a leveraged/inverse ETF, a
    closed-end / mutual fund, an ``LP`` in the name, a last price outside
    ``$10-$350``, or a *known* sub-$1B cap / sub-1M volume. Ordinary ETFs and
    ADRs of operating companies are allowed. ``unvetted_notes`` lists what we
    simply don't know (missing cap, missing volume, unknown security type) --
    the row stays, with the notes shown on hover. Market cap isn't asked of an
    ETF (AUM, not cap, and we're choosing to allow them).
    """
    fund = fund or {}
    kind = fund.get("type")
    cap = fund.get("market_cap_b")
    vol = fund.get("avg_vol_10d_m")
    is_etf = kind == "etf"

    if name and _LP_IN_NAME.search(name):
        return f"'{name.strip()}' looks like an LP", []
    if kind in _EXCLUDED_TYPES:
        return f"excluded security type ({kind.replace('_', ' ')})", []
    if kind is None and sector_is_leveraged_etf(ticker):
        return "leveraged/inverse ETF", []
    if kind is None and sector_is_fund(ticker):
        return "closed-end / mutual fund, not common stock", []
    if last_price is not None and not (CSP_PRICE_MIN <= last_price <= CSP_PRICE_MAX):
        return f"last price ${last_price:,.2f} outside ${CSP_PRICE_MIN:.0f}-${CSP_PRICE_MAX:.0f}", []
    if cap is not None and not is_etf and cap < CSP_MIN_MARKET_CAP_B:
        return f"market cap ${cap:.2f}B < ${CSP_MIN_MARKET_CAP_B:.0f}B", []
    if vol is not None and vol < CSP_MIN_AVG_VOL_M:
        return f"10d avg volume {vol:.2f}M < {CSP_MIN_AVG_VOL_M:.0f}M", []

    notes: list[str] = []
    if kind is None and not sector_of(ticker):  # "adr" is fine; "etf" is fine
        notes.append("security type unknown")
    if cap is None and not is_etf:
        notes.append("market cap unknown")
    if vol is None:
        notes.append("10d volume unknown")
    if last_price is None:
        notes.append("last price unknown")
    return None, notes


CSP_ELIGIBILITY_QUALIFIED = "qualified"
CSP_ELIGIBILITY_UNVERIFIED = "unverified"


def _csp_vetting(unvetted: list[str], fund: dict[str, Any]) -> dict[str, Any]:
    """A shown candidate's eligibility record. ``status`` is QUALIFIED when
    every eligibility check (security type, price, market cap, volume) had
    data and passed, UNVERIFIED when none failed but at least one couldn't be
    checked (named in ``unvetted``). An excluded ticker never gets a row.
    Eligibility is not company quality: nothing loaded here (no earnings,
    profitability, debt or valuation data) can assess the business."""
    return {
        "status": CSP_ELIGIBILITY_UNVERIFIED if unvetted else CSP_ELIGIBILITY_QUALIFIED,
        "unvetted": unvetted,
        "type": fund.get("type"),
        "market_cap_b": fund.get("market_cap_b"),
        "avg_vol_10d_m": fund.get("avg_vol_10d_m"),
    }


def _find_history_header(path: str) -> str | None:
    """The 'Run Date...' header line of a broker export, if this file has one."""
    head = peek_text(path)
    if head is None:
        return None
    return next((line for line in head.splitlines() if line.lower().startswith("run date")), None)


def _is_multi_account_header(header: str) -> bool:
    columns = {col.strip().strip('"').lower() for col in header.split(",")}
    return {"account", "account number"}.issubset(columns)


def looks_like_multi_account_export(path: str) -> bool:
    """Fidelity's combined, "Accounts_History.csv"-style download: every
    linked account's transactions in one file, distinguished by 'Account'/
    'Account Number' columns the single-account 'History_for_Account_*.csv'
    export never has.

    Not supported yet (see ``docs/ingest.md``, "File kinds and modules"): its other
    column names don't match this parser's expected header either (``Amount``
    vs. ``Amount ($)``, ``Price`` vs. ``Price ($)``, etc.), so importing it as
    an ordinary export would silently zero out every dollar amount rather
    than fail loudly -- and even with the names fixed, there's still no
    per-row account column plumbed through to split trades by, which would
    merge different real accounts' cycles together. Kept out of
    :func:`looks_like_export` (and therefore out of discovery, uploads, and
    the dataset picker) until that's built.
    """
    header = _find_history_header(path)
    return header is not None and _is_multi_account_header(header)


def looks_like_export(path: str) -> bool:
    """Cheap header peek: does this CSV look like a *supported* broker history export?

    Keeps generated output and unrelated CSVs out of discovery and out of the
    dashboard's file picker, without paying for a full parse. A file that
    otherwise looks like an export but carries 'Account'/'Account Number'
    columns is Fidelity's multi-account download, not the single-account
    dialect this parser handles -- see :func:`looks_like_multi_account_export`.
    """
    header = _find_history_header(path)
    if header is None:
        return False
    return not _is_multi_account_header(header)


def discover_exports(directories: Sequence[str] = EXPORT_DIRS) -> list[str]:
    """Every broker export we can find, so no account number is hard-coded."""
    found: list[str] = []
    for directory in directories:
        if not os.path.isdir(directory):
            continue
        for entry in sorted(os.listdir(directory)):
            path = os.path.join(directory, entry)
            if entry.lower().endswith(".csv") and looks_like_export(path):
                found.append(path)
    return found


def discover_multi_account_exports(directories: Sequence[str] = EXPORT_DIRS) -> list[str]:
    """Every not-yet-supported multi-account export found, so callers can
    tell the user it was seen and skipped, rather than it vanishing silently
    the way ``discover_exports`` (correctly) leaves it out.
    """
    found: list[str] = []
    for directory in directories:
        if not os.path.isdir(directory):
            continue
        for entry in sorted(os.listdir(directory)):
            path = os.path.join(directory, entry)
            if entry.lower().endswith(".csv") and looks_like_multi_account_export(path):
                found.append(path)
    return found


# --------------------------------------------------------------------------
# Filters
# --------------------------------------------------------------------------


@dataclass
class Filters:
    tickers: list[str] = field(default_factory=list)
    start: date | None = None
    end: date | None = None
    statuses: list[str] = field(default_factory=list)

    @classmethod
    def from_query(cls, query: dict[str, list[str]]) -> "Filters":
        def first(key: str) -> str | None:
            values = query.get(key)
            return values[0].strip() if values and values[0].strip() else None

        def csv_list(key: str) -> list[str]:
            raw = first(key)
            return [part.strip().upper() for part in raw.split(",") if part.strip()] if raw else []

        def parse_day(key: str) -> date | None:
            raw = first(key)
            if not raw:
                return None
            try:
                return datetime.strptime(raw, "%Y-%m-%d").date()
            except ValueError:
                return None

        return cls(
            tickers=csv_list("tickers"),
            start=parse_day("start"),
            end=parse_day("end"),
            statuses=csv_list("status"),
        )

    def matches_transaction(self, transaction: Transaction) -> bool:
        if self.tickers and transaction.underlying not in self.tickers:
            return False
        if self.start and transaction.event_date < self.start:
            return False
        if self.end and transaction.event_date > self.end:
            return False
        return True


# --------------------------------------------------------------------------
# Serialization helpers
# --------------------------------------------------------------------------

def _money(value: float | None) -> float | None:
    return round(value, 2) if value is not None else None


def _money_books(books: dict[str, dict[str, float]]) -> dict[str, dict[str, float | None]]:
    """``metrics.option_books`` rounded to the cent, field by field."""
    return {name: {key: _money(value) for key, value in fields.items()} for name, fields in books.items()}


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value else None


def _iso_dt(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _not_yet_in_snapshot(transaction: Transaction, snapshot_day: date) -> bool:
    """Whether a ledger row happened too late to be reflected in a Positions
    snapshot taken on ``snapshot_day``.

    Assignment rows carry their true date inline ("AS OF 09-18-26"), parsed
    into ``as_of_date``; ordinary rows have none and are judged by
    ``run_date``, which for them *is* the real posting day. ``>=`` for the
    former, plain ``>`` for the latter: a same-day assignment settles after
    the close, so a snapshot dated that day can't contain it yet, while an
    ordinary same-day trade is assumed already in the snapshot and must not
    be counted twice. The ledger has dates only, so a trade placed later in
    the day than an intraday snapshot is the one case this can miss.
    """
    if transaction.as_of_date is not None:
        return transaction.as_of_date >= snapshot_day
    return transaction.run_date > snapshot_day


def _leg_result(leg: OptionLeg) -> str | None:
    """"WIN"/"LOSS"/"FLAT" for a closed leg, by its own realized_pl -- the
    same three-way split win_rate_pct's wins/losses counters use (a leg
    closed at exactly $0 counts toward neither). None while still open: the
    ledger's Result column should show a dash, never guess a premature
    verdict on a leg that hasn't finished closing.
    """
    if leg.is_open:
        return None
    if leg.realized_pl > 1e-9:
        return "WIN"
    if leg.realized_pl < -1e-9:
        return "LOSS"
    return "FLAT"


def _roll_chain_membership(cycle: Cycle) -> tuple[dict[str, tuple[str, str]], list[dict[str, Any]]]:
    """``{leg_id: (chain_id, chain_status)}`` for every leg any roll chain
    (see :func:`wheel.metrics.roll_chains`) ever touched, plus
    ``open_chain_credits``: ``{chain_id, net_cash}`` for every still-open
    chain -- a per-chain breakdown of the headline ``open_roll_credit``
    total, for when more than one chain is open at once. ``chain_id`` is just
    this chain's rank in ``roll_chains``' own (deterministic) discovery
    order, stable within one build, not a persistent identity across them.
    Feeds the ledger rows' own Roll chain column (``_trade_log_engine_rows``),
    the leg list the Trade Log's Wheel timeline chart draws
    (``_trade_log_entry``'s ``legs``), and the Roll rate summary cell, so
    none of the three can ever disagree about which chain a leg belongs to.
    """
    chain_of: dict[str, tuple[str, str]] = {}
    open_chain_credits: list[dict[str, Any]] = []
    for i, chain in enumerate(roll_chains(cycle)):
        chain_id = f"RC{i + 1}"
        for leg_id in chain["leg_ids"]:
            chain_of[leg_id] = (chain_id, chain["status"])
        if chain["status"] == "OPEN":
            open_chain_credits.append({"chain_id": chain_id, "net_cash": _money(chain["net_cash"])})
    return chain_of, open_chain_credits




def _capital_point(point) -> dict[str, Any]:
    """Serialize one day of committed capital.

    ``total`` is summed from the already-rounded components rather than rounded
    independently, so the figure in the tooltip and table always equals the parts
    beside it -- rounding each separately lets them disagree by a cent or two, and
    the chart builds its stack height from the components.
    """
    put = _money(point.put_collateral)
    stock = _money(point.stock_basis)
    call = _money(point.call_collateral)
    long_premium = _money(point.long_premium)
    spread = _money(point.spread_collateral)
    idle_stock = _money(point.idle_stock_basis)
    return {
        "date": _iso(point.day),
        "put": put,
        "stock": stock,
        "call": call,
        "long": long_premium,
        "spread": spread,
        "total": round(put + stock + call + long_premium + spread, 2),
        # `stock` split by whether a covered call is currently written against
        # the shares (see CapitalPoint.idle_stock_basis / .working_capital):
        #   idle_stock = shares held with no call -- capital not earning premium
        #   call_stock = shares held whose real cost basis backs an open call
        # These two + `call` (the strike proxy for pre-export call-backed shares)
        # are the full "shares held" story the Capital deployed chart bands.
        "idle_stock": idle_stock,
        "call_stock": round((stock or 0.0) - (idle_stock or 0.0), 2),
    }


def _cached_cycle_metrics(
    cache: dict[tuple[str, date, float | None, float], Any] | None,
    cycle: Cycle,
    through: date,
    *,
    current_price: float | None,
    dividends: float,
    option_mark_prices: dict[str, float] | None = None,
) -> Any:
    """cycle_metrics(), memoized by ``cache`` when the caller supplies one.

    The trade log and the hedge banner each call this for the same cycle within one dashboard build, always with the same
    (cycle, through, current_price, dividends) -- without this, that's the
    same cycle_metrics()/roll_chains() work redone 2-3 times per cycle for
    an identical result. ``cache=None`` (tests, one-off callers) just calls
    straight through with no memoization. ``option_mark_prices`` isn't part
    of the cache key: it comes from the one Positions snapshot a whole
    dashboard build shares, so it never varies across these calls within a
    single build.
    """
    if cache is None:
        return cycle_metrics(
            cycle, through, current_price=current_price, dividends=dividends, option_mark_prices=option_mark_prices
        )
    key = (cycle.cycle_id, through, current_price, dividends)
    result = cache.get(key)
    if result is None:
        result = cycle_metrics(
            cycle, through, current_price=current_price, dividends=dividends, option_mark_prices=option_mark_prices
        )
        cache[key] = result
    return result


def _roll_events_payload(cycle: Cycle) -> list[dict[str, Any]]:
    """Every same-day roll on this cycle, each roll's own net credit/debit
    and direction (up/down/out), plus exactly which legs it closed and
    opened. Shared by the cycle payload (the Dashboard's Wheel timelines
    chart, cycle drill-down) and the Trade Log entry (its Wheel timeline
    chart), so both ever read the same roll bookkeeping.
    """
    return [
        {
            "roll_id": roll.roll_id,
            "date": _iso(roll.date),
            "right": roll.right,
            "direction": roll.direction,
            "net_credit": _money(roll.net_credit),
            "closed": [
                {**item, "expiry": _iso(item["expiry"]), "cash": _money(item["cash"])} for item in roll.closed
            ],
            "opened": [
                {**item, "expiry": _iso(item["expiry"]), "cash": _money(item["cash"])} for item in roll.opened
            ],
        }
        for roll in cycle.rolls
    ]


def _assignment_events_payload(cycle: Cycle) -> list[dict[str, Any]]:
    """Every option assignment / call-away on this cycle, the share
    movement it caused. Shared by the cycle payload and the Trade Log
    entry's Wheel timeline chart, which uses it to tell an assigned share
    lot apart from an ordinary purchase (see drawTimelineStock in app.js).
    """
    return [
        {
            "date": _iso(item.date),
            "symbol": item.occ_symbol,
            "right": item.right,
            "strike": item.strike,
            "contracts": item.contracts,
            "shares": item.shares,
            "direction": item.direction,
            "cash": _money(item.cash),
            "synthetic": item.synthetic,
            "note": item.note,
        }
        for item in cycle.assignments
    ]


def _share_lots_payload(cycle: Cycle, *, untracked_shares: float = 0.0) -> list[dict[str, Any]]:
    """Every share lot this cycle ever held, with its full disposal
    history, so a timeline chart can draw each lot's holding period and
    mark its sale(s) / call-away(s). Shared by the cycle payload and the
    Trade Log entry's Wheel timeline chart. ``untracked_shares``: see
    ``metrics.lot_option_credit`` (a call's premium is split over them too).
    """
    credit = lot_option_credit(cycle, untracked_shares=untracked_shares)
    return [
        {
            "lot_id": lot.lot_id,
            "acquired": _iso(lot.acquired),
            "shares": lot.shares,
            "basis_per_share": lot.basis_per_share,  # tax basis: raw assignment/purchase price
            "net_adjusted_cost_basis": _money(net_adjusted_cost_basis(cycle, lot, credit=credit)),
            "remaining": lot.remaining,
            "source": lot.source,
            "synthetic": lot.synthetic,
            "basis_known": lot.basis_known,
            "cost": _money(lot.cost),
            # When shares from this lot left, so the timeline can draw the
            # holding period and mark each sale/call-away.
            "disposals": [
                {
                    "date": _iso(d["date"]),
                    "shares": d["shares"],
                    "price": round(d["proceeds"] / d["shares"], 4) if d["shares"] else None,
                    "realized": _money(d["realized"]),
                }
                for d in lot.disposals
            ],
        }
        for lot in cycle.share_lots
    ]


def _cycle_payload(
    cycle: Cycle,
    through: date,
    *,
    current_price: float | None = None,
    dividends: float = 0.0,
    option_mark_prices: dict[str, float] | None = None,
) -> dict[str, Any]:
    # Never read from the shared metrics cache: it holds full-history wheels
    # keyed by cycle_id, and a date-filtered wheel has the same id but fewer
    # trades, so the cache would return the wrong wheel's figures.
    metrics = cycle_metrics(
        cycle, through, current_price=current_price, dividends=dividends, option_mark_prices=option_mark_prices
    )
    payload = {key: value for key, value in asdict(metrics).items()}
    payload["start_date"] = _iso(metrics.start_date)
    payload["end_date"] = _iso(metrics.end_date)
    payload["win_rate_pct"] = metrics.win_rate_pct
    payload["roll_rate_pct"] = metrics.roll_rate_pct
    payload["kind"] = cycle.kind  # "wheel" | "directional" | "hold"
    payload["last_activity"] = _iso(cycle.last_activity)
    # CycleMetrics already exposes integer `rolls` / `assignments` counts, so the
    # detail lists take distinct names rather than shadowing them.
    payload["legs"] = leg_rows(cycle)
    payload["roll_events"] = _roll_events_payload(cycle)
    payload["assignment_events"] = _assignment_events_payload(cycle)
    payload["share_lots"] = _share_lots_payload(cycle)
    payload["spreads"] = [
        {
            "spread_id": spread.spread_id,
            "right": spread.right,
            "expiry": _iso(spread.expiry),
            "open_date": _iso(spread.open_date),
            "short_leg_id": spread.short_leg_id,
            "long_leg_id": spread.long_leg_id,
            "paired_contracts": spread.paired_contracts,
            "short_strike": spread.short_strike,
            "long_strike": spread.long_strike,
            "collateral": _money(spread.collateral_per_contract * spread.paired_contracts),
            "net_credit": _money(spread.net_credit),
            "capital_estimated": spread.capital_estimated,
        }
        for spread in cycle.spreads
    ]
    payload["capital"] = [_capital_point(point) for point in capital_timeline(cycle, through)]
    return payload


# --------------------------------------------------------------------------
# Trade Log -- one wheel's transactions, end to end.
#
# Always built from the account's *full* history (``all_cycles``), never the
# filtered slice: a wheel is a historical unit, so a date/ticker/status filter
# must not slice it in half here. Two attribution paths, chosen per underlying
# (see ``Dashboard._build_trade_log``):
#   * common -- filter raw ``Transaction``s by underlying + inclusive date span,
#     safe only when a ticker's cycles are strictly separated in time;
#   * engine-exact -- derive rows from the engine's own ``cycle_id``-tagged
#     legs/closes/assignments, used when two same-ticker cycles touch or overlap
#     (a legal same-day close/reopen). Its one cost: legs carry commission and
#     fees combined, so those rows show a single Fees figure.
# --------------------------------------------------------------------------

_OPEN_TYPE = {
    (STO, "P"): "Sell Put",
    (STO, "C"): "Sell Call",
    (BTO, "P"): "Buy Put",
    (BTO, "C"): "Buy Call",
}
_CLOSE_TYPE = {
    (BTC, "P"): "Buy Put",
    (BTC, "C"): "Buy Call",
    (STC, "P"): "Sell Put",
    (STC, "C"): "Sell Call",
    (EXPIRED, "P"): "Put Expired",
    (EXPIRED, "C"): "Call Expired",
    (ASSIGNED, "P"): "Put Assigned",
    (ASSIGNED, "C"): "Call Assigned",
}


# Trade Log row types that move shares on or off the book (never contracts) --
# used to carry a running share count down the ledger for the break-even column.
_SHARE_ROW_TYPES = frozenset(
    {"Buy Shares", "Sell Shares", "Shares Assigned", "Shares Called Away"}
)

# Open-hedge banner: how many days before a long protective leg's expiry the
# advice flips from "keep writing premium against it" to "wind it down."
HEDGE_WIND_DOWN_DAYS = 60  # the user's "two months"
HEDGE_EXPIRING_DAYS = 7

# Once a hedge's intrinsic value alone covers this much of what it originally
# cost, it has stopped behaving like decaying insurance -- it's carrying a
# same-size directional bet on top. Below this it's still mostly time value
# and the runway/wind-down "salvage its time value" framing still applies.
HEDGE_DEEP_ITM_COST_FRACTION = 0.5

# The whole-account and wheel-only XIRR comparisons replay the same cash-flow
# timing into each of these indices. SPY stays first (and keeps the legacy
# ``benchmark`` payload key to itself); the rest are additional lines.
BENCHMARK_TICKERS = ("SPY", "QQQ")

# Yahoo's free quote feed carries no risk-free rate, so the Black-Scholes
# Greeks on the directional (LC/LP) Trade Log card use this as a fixed stand-in
# (roughly a recent short-term T-bill yield) -- a documented assumption, not a
# fetched one. It has only a second-order effect on delta/gamma/vega and a
# small one on theta; it is never presented to the user as a live rate.
DIRECTIONAL_RISK_FREE_RATE_ASSUMPTION = 0.045


def _close_return_pct(open_price: float | None, close_price: float | None, side: str) -> float | None:
    """Realized return on the contract this closing fill shut, as a % of the
    premium at open. Short: ``(open - close) / open`` -- a put sold at 0.50 and
    bought back at 0.25 kept 50%. Long: ``(close - open) / open`` -- a call
    bought at 1.00 and sold at 0.20 lost 80%. Expiry/assignment closes at 0.
    """
    if not open_price:
        return None
    settle = 0.0 if close_price is None else close_price
    gain = (settle - open_price) if side == LONG else (open_price - settle)
    return 100.0 * gain / open_price


# A ticker charge (ADR depositary fee, foreign tax withheld) listed with the
# wheel's dividends, which it reduces.
DIVIDEND_CHARGE_TYPE = "Dividend tax/fee"


def _trade_log_txn_type(transaction: Transaction, dividend_row_ids: set[int]) -> str:
    if transaction.row_id in dividend_row_ids:
        return "Dividend" if transaction.amount >= 0 else DIVIDEND_CHARGE_TYPE
    if transaction.action == BUY_STOCK:
        return "Buy Shares"
    if transaction.action == SELL_STOCK:
        return "Sell Shares"
    right = transaction.right or ""
    if transaction.action in (STO, BTO):
        return _OPEN_TYPE.get((transaction.action, right), "Other")
    if transaction.action in (BTC, STC, EXPIRED, ASSIGNED):
        return _CLOSE_TYPE.get((transaction.action, right), "Other")
    return "Other"


# CSP / CC / LP / LC -- the same leg-class codes the Open option positions table
# shows. `None` for a stock or dividend row.
def _code_for(right: str, short: bool) -> str:
    if short:
        return "CSP" if right == "P" else "CC"
    return "LP" if right == "P" else "LC"


def _leg_type_code(right: str | None, side: str) -> str | None:
    if right not in ("P", "C"):
        return None
    return _code_for(right, side == SHORT)


def _txn_type_code(transaction: Transaction) -> str | None:
    right = transaction.right
    if right not in ("P", "C"):
        return None
    action = transaction.action
    if action == STO:
        short = True
    elif action == BTO:
        short = False
    elif action in (BTC, ASSIGNED):
        short = True  # closing / assignment of a short leg
    elif action == STC:
        short = False  # selling to close a long leg
    elif action == EXPIRED:
        # side isn't in the action; closing a short reads +, a long reads -.
        short = (transaction.contracts or 0.0) >= 0
    else:
        return None
    return _code_for(right, short)


def _trade_log_raw_row(
    transaction: Transaction,
    type_: str,
    close_return_pct: float | None = None,
    *,
    is_settled: bool = False,
    is_open_long: bool = False,
) -> dict[str, Any]:
    quantity = abs(transaction.contracts)
    is_csp_open = (
        transaction.action == STO
        and transaction.right == "P"
        and transaction.strike is not None
    )
    csp = transaction.strike * OPTION_MULTIPLIER * quantity if is_csp_open else None
    return {
        "type": type_,
        "type_code": _txn_type_code(transaction),
        "date": _iso(transaction.event_date),
        "expiration": _iso(transaction.expiry),
        "strike": transaction.strike,
        "quantity": quantity,
        # Signed: long/bought positive, short/sold negative. `contracts` already
        # carries that sign from the parser; 0 (a dividend) becomes None so the
        # column shows a dash rather than "+0".
        "signed_quantity": transaction.contracts or None,
        "price": transaction.price,
        "initial_csp_collateral": _money(csp),
        "fees": _money(transaction.fees),
        "commission": _money(transaction.commission),
        "net_cash_flow": _money(transaction.amount),
        # Only a closing fill has one; filled in by the caller, which knows the
        # opening price of the contract this row shut.
        "close_return_pct": close_return_pct,
        # This row belongs to a position that is no longer active -- a fully
        # closed leg (its open *and* its closes), a sale, an expiry. The
        # frontend greys the whole row. The caller resolves it against the
        # engine's leg state; see `_trade_log_entry`.
        "is_settled": is_settled,
        # A bought (long) option leg with no matching close yet -- an open
        # protective put / directional long. The frontend keeps this row
        # highlighted for as long as it stays unpaired.
        "is_open_long": is_open_long,
        "synthetic": False,
        # Not an option leg -- no win/loss verdict, no roll chain.
        "result": None,
        "chain_id": None,
        "chain_status": None,
        "_sort": (transaction.event_date, 1, transaction.row_id),
    }


def _dividend_split_payload(allocation: DividendAllocation) -> dict[str, Any] | None:
    """How a dividend row's amount was split between this wheel and shares
    held outside it, for the row's tooltip. ``None`` when the row went whole
    by payment date (no dividend history for the ticker)."""
    if allocation.method != SPLIT_BY_EX_DATE:
        return None
    return {
        "paid": _money(allocation.row.amount),
        "wheel_part": _money(allocation.amount),
        "ex_date": _iso(allocation.ex_date),
        "per_share": allocation.per_share,
        "wheel_shares": round(allocation.wheel_shares, 4),
        "paid_shares": round(allocation.paid_shares, 4),
    }


def _trade_log_engine_rows(cycle: Cycle, chain_of: dict[str, tuple[str, str]]) -> list[dict[str, Any]]:
    """Rows for one cycle taken from the engine's own structures -- exact
    ``cycle_id`` attribution, no date-boundary ambiguity, and (unlike a raw
    broker row) always exactly one leg: a single BTC that FIFO-closes two
    separately-opened lots at once becomes two rows here, one per lot, each
    with its own Return %/Result instead of one row blending both. Commission
    and fees are combined on a leg (the engine never tracks them separately
    per lot), so those rows report a single Fees figure. ``chain_id``/
    ``chain_status`` (from :func:`_roll_chain_membership`) are stamped on
    every row for a leg that belongs to a roll chain, open or close alike;
    ``result`` (this leg's own win/loss verdict -- see :func:`_leg_result`)
    only ever appears on the close row where the leg actually finishes.
    """
    rows: list[dict[str, Any]] = []
    for leg in cycle.legs:
        is_csp_open = leg.open_action == STO and leg.right == "P"
        csp = leg.strike * OPTION_MULTIPLIER * leg.contracts if is_csp_open else None
        chain_id, chain_status = chain_of.get(leg.leg_id, (None, None))
        rows.append(
            {
                "type": _OPEN_TYPE.get((leg.open_action, leg.right), "Other"),
                "type_code": _leg_type_code(leg.right, leg.side),
                "date": _iso(leg.open_date),
                "expiration": _iso(leg.expiry),
                "strike": leg.strike,
                "quantity": leg.contracts,
                "signed_quantity": -leg.contracts if leg.open_action == STO else leg.contracts,
                "price": leg.open_price,
                "initial_csp_collateral": _money(csp),
                "fees": _money(leg.open_fees),
                "commission": None,
                "net_cash_flow": _money(leg.open_cash),
                "close_return_pct": None,
                "is_settled": not leg.is_open,
                "is_open_long": leg.is_open and leg.side == LONG,
                "synthetic": False,
                "result": None,  # not known at open
                "chain_id": chain_id,
                "chain_status": chain_status,
                "_sort": (leg.open_date, 0, 0),
                "_fill": (leg.leg_id, None),
            }
        )
        for close_index, close in enumerate(leg.closes):
            rows.append(
                {
                    "type": _CLOSE_TYPE.get((close.action, leg.right), "Other"),
                    "type_code": _leg_type_code(leg.right, leg.side),
                    "date": _iso(close.date),
                    "expiration": _iso(leg.expiry),
                    "strike": leg.strike,
                    "quantity": close.contracts,
                    # Closing a short is a buy (+), closing a long is a sell (-).
                    "signed_quantity": close.contracts if leg.open_action == STO else -close.contracts,
                    "price": close.price,
                    "initial_csp_collateral": None,
                    "fees": _money(close.fees),
                    "commission": None,
                    "net_cash_flow": _money(close.cash),
                    "close_return_pct": _close_return_pct(leg.open_price, close.price, leg.side),
                    "is_settled": not leg.is_open,
                    "is_open_long": False,
                    "synthetic": False,
                    # None until the leg's *last* contract closes (a partial
                    # close leaves it still open, with no verdict yet).
                    "result": _leg_result(leg),
                    "chain_id": chain_id,
                    "chain_status": chain_status,
                    "_sort": (close.date, 1, 0),
                    "_fill": (leg.leg_id, close_index),
                }
            )
    return rows


def _trade_log_assignment_row(assignment, *, is_settled: bool) -> dict[str, Any]:
    acquire = assignment.direction == "ACQUIRE"
    return {
        "type": "Shares Assigned" if acquire else "Shares Called Away",
        "type_code": None,  # a stock leg, no option-class badge
        "date": _iso(assignment.date),
        "expiration": None,
        "strike": assignment.strike,
        "quantity": assignment.shares,
        "signed_quantity": assignment.shares if acquire else -assignment.shares,
        "price": assignment.strike,
        "initial_csp_collateral": None,
        "fees": 0.0,
        "commission": 0.0,
        "net_cash_flow": _money(assignment.cash),
        "close_return_pct": None,
        "is_settled": is_settled,
        "is_open_long": False,
        "synthetic": assignment.synthetic,
        "result": None,
        "chain_id": None,
        "chain_status": None,
        "_sort": (assignment.date, 2, 0),
    }


def _open_covered_call_shares(cycle: Cycle) -> float:
    """Shares already backing a call: 100 per still-open short covered-call
    contract. Expired, bought-back and assigned contracts are closed, so
    they no longer count."""
    return sum(
        leg.remaining_contracts * OPTION_MULTIPLIER
        for leg in cycle.legs
        if leg.is_open and leg.side == SHORT and leg.strategy == COVERED_CALL
    )


def _cc_exit_share_blocks(
    cycle: Cycle,
    untracked_shares: float,
    untracked_cost_per_share: float | None,
    lot_credit,
) -> list[ccexit.ShareBlock]:
    """Every share held, oldest first, the order the engine sells lots in
    (FIFO). Shares from before the oldest loaded export come first; then
    each tracked lot in the order it was acquired."""
    blocks: list[ccexit.ShareBlock] = []
    if untracked_shares > 1e-9:
        blocks.append(ccexit.ShareBlock(untracked_shares, untracked_cost_per_share, lot_credit.untracked))
    for lot in cycle.share_lots:
        if lot.remaining > 1e-9:
            cost = lot.basis_per_share if lot.basis_known else None
            blocks.append(ccexit.ShareBlock(lot.remaining, cost, lot_credit.by_lot.get(lot.lot_id, 0.0)))
    return blocks


def _lot_break_even_on(
    cycle: Cycle,
    day: date,
    untracked_shares: float,
    *,
    same_day_lots_arrived: bool,
    later_same_day_fills: frozenset = frozenset(),
    opening_shares_left: float = 0.0,
    opening_cost_per_share: float | None = None,
) -> float | None:
    """The per-lot Breakeven as it stood on ``day``: each tracked lot held
    then, at its raw cost less the option cash it had earned by then
    (``metrics.lot_option_credit``), weighted by shares held. The same figure
    the summary's ``break_even_per_share`` is today; feeds the Trade Log's
    running Profit Target. ``same_day_lots_arrived``: whether the ledger has
    reached the share row that brings in a lot acquired on ``day`` (earlier
    rows that day, e.g. the option side of an assignment, come before it).
    ``later_same_day_fills``: option fills on ``day`` that come after the
    ledger row being figured, left out so the figure stops at that row.
    ``opening_shares_left`` / ``opening_cost_per_share``: shares from before
    the loaded history still held then, spread in at the same cost the row's
    cost basis gives them (``profittarget.breakeven_over_same_shares``)."""
    credit = lot_option_credit(
        cycle, untracked_shares=untracked_shares, through=day, exclude_fills=later_same_day_fills
    )
    weighted: list[tuple[float, float]] = []
    for lot in cycle.share_lots:
        arrived = lot.acquired < day or (lot.acquired == day and same_day_lots_arrived)
        if not arrived or lot.basis_per_share is None or lot.shares <= 0:
            continue
        held = lot.shares - sum(d["shares"] for d in lot.disposals if d["date"] <= day)
        if held > 1e-9:
            weighted.append((held, lot.basis_per_share - credit.by_lot.get(lot.lot_id, 0.0)))
    total = sum(qty for qty, _ in weighted)
    return profittarget.breakeven_over_same_shares(
        sum(qty * value for qty, value in weighted) / total if total > 1e-9 else None,
        total,
        opening_shares_left,
        opening_cost_per_share,
        credit.untracked,
    )


def _cc_exit_payload(result: ccexit.CcExit, ticker: str | None = None) -> dict[str, Any]:
    """The CC TO EXIT fields every table copies verbatim from its wheel.
    ``cc_to_exit`` is the primary call's strike (sortable): the first call
    that qualified, ``None`` when none did. ``cc_to_exit_calls_qualifying``
    counts every qualifying call (one per 100 uncovered shares), so a table
    can say when there are more. ``cc_to_exit_label`` is what to show instead
    (ALL SHARES COVERED / NO QUALIFYING CC), ``None`` when there's a strike or
    no shares at all."""
    primary = result.primary
    pick = primary.pick if primary else None
    return {
        "cc_to_exit": _money(result.strike),
        "cc_to_exit_calls_qualifying": len(result.recommended_calls),
        "cc_to_exit_status": result.status,
        "cc_to_exit_label": ccexit.STATUS_LABELS.get(result.status),
        # The tooltip, as a structured card (wheel/tooltipcard.py); None with no shares.
        "cc_to_exit_card": ccexit.tooltip_card(result, ticker),
        "cc_to_exit_detail": {
            "shares_held": round(result.shares_held, 4),
            "covered_shares": round(result.covered_shares, 4),
            "uncovered_shares": round(result.uncovered_shares, 4),
            "unallocated_shares": round(result.unallocated_shares, 4),
            # Every call, one per 100 uncovered shares, oldest first.
            "calls": [_cc_call_payload(call) for call in result.calls],
            "primary_call": primary.number if primary else None,
            "lot_cost": _money(primary.lot_cost) if primary else None,
            "strike_floor": _money(primary.floor) if primary else None,
            "expiry": _iso(result.expiry),
            "days_to_expiry": result.days_to_expiry,
            "delta": round(pick.delta, 4) if pick else None,
            "mid_premium": _money(pick.mid_premium) if pick else None,
            "net_premium": _money(pick.net_premium) if pick else None,
            # Three distinct figures, never blended: the stock-only gain/loss
            # at the strike, the option cash these same shares already earned
            # (metrics.lot_option_credit), and the lot-level P&L if assigned
            # (stock + new call net premium + that earlier cash - sale fee).
            # The whole-wheel realized P&L is a separate Trade Log field.
            "stock_pnl_if_assigned": _money(pick.stock_pnl) if pick else None,
            "prior_option_credit": _money(primary.prior_credit) if primary else None,
            "sale_fee_if_assigned": _money(pick.sale_fee) if pick else None,
            "projected_assignment_pnl": _money(pick.projected_assignment_pnl) if pick else None,
            "expiry_in_window": result.expiry_in_window,
            "option_fee_per_contract": round(result.fees.option_fee_per_contract, 4),
            "option_fee_source": result.fees.option_fee_source,
            "sale_fee_rate_per_million": round(result.fees.sale_fee_rate * 1_000_000, 4),
            "sale_fee_source": result.fees.sale_fee_source,
            "reason": result.reason,
            # The one chain snapshot and calculation every display of this
            # result shares: Yahoo's market time on the chain, when this app
            # fetched it, and when this build computed CC TO EXIT.
            "quotes_as_of": _iso_dt(result.quotes_as_of),
            "chain_fetched_at": _iso_dt(result.fetched_at),
            "calculated_at": _iso_dt(result.calculated_at),
            # Historical resistance around the pick: context, never a
            # selection input. None without a recommended strike.
            "resistance": _resistance_payload(primary) if primary else None,
        },
    }


def _cc_call_payload(call: ccexit.CallPlan) -> dict[str, Any]:
    """One covered call's own figures, for the detail list and the card."""
    pick = call.pick
    return {
        "number": call.number,
        "status": call.status,
        "reason": call.reason,
        "lot_cost": _money(call.lot_cost),
        "strike_floor": _money(call.floor),
        "strike": _money(call.strike),
        "delta": round(pick.delta, 4) if pick and pick.delta is not None else None,
        "projected_assignment_pnl": _money(pick.projected_assignment_pnl) if pick else None,
    }


def _price_zone_payload(zone: pricezones.PriceZone | None) -> dict[str, Any] | None:
    if zone is None:
        return None
    return {
        "low": _money(zone.low),
        "high": _money(zone.high),
        "score": round(zone.score, 1),
        "touches": zone.touches,
        "touch_days": [_iso(day) for day in zone.touch_days],
        "sessions_since_last_touch": zone.sessions_since_last_touch,
        "avg_reaction_pct": round(zone.avg_reaction_pct, 2),
        "breaks": zone.breaks,
        "moving_averages_near": list(zone.moving_averages_near),
    }


def _resistance_payload(call: ccexit.CallPlan) -> dict[str, Any] | None:
    """CC TO EXIT's one resistance result (``ccexit.resistance_context``):
    the most useful zone, where the strike sits against it, the nearest
    zone under / around / over the strike, and the advice for every
    qualifying strike (``ccexit.candidate_guidance``). ``zone`` is None with
    ``reason`` saying why there is no meaningful resistance."""
    context = call.resistance
    if context is None:
        return None
    guidance = [ccexit.candidate_guidance(call, candidate) for candidate in call.candidates]
    return {
        "found": context.zone is not None,
        "zone": _price_zone_payload(context.zone),
        "strength_label": context.strength_label,
        "relationship": context.relationship,
        "distance_from_strike_pct": round(context.distance_pct, 2) if context.distance_pct is not None else None,
        "near": context.near,
        "reason": context.reason,
        "meaningful_zones": context.meaningful_zones,
        "nearest_below_strike": _price_zone_payload(context.below),
        "around_strike": _price_zone_payload(context.at),
        "nearest_above_strike": _price_zone_payload(context.above),
        "sessions_analyzed": context.sessions_analyzed,
        "limitations": list(context.limitations),
        "strike_guidance": [
            {"strike": item.strike, "position": item.position, "label": item.label, "text": item.text}
            for item in guidance
            if item is not None
        ],
    }


CC_EXIT_FIELDS = (
    "cc_to_exit",
    "cc_to_exit_status",
    "cc_to_exit_label",
    "cc_to_exit_card",
    "cc_to_exit_detail",
)


def _cc_exit_fields(wheel: dict[str, Any] | None) -> dict[str, Any]:
    """A Trade Log wheel's CC TO EXIT fields, copied as-is onto any other
    table's row -- the only way a table gets them, so none can disagree."""
    wheel = wheel or {}
    return {key: wheel.get(key) for key in CC_EXIT_FIELDS}


_chain_quotes = creditspreads.chain_quotes_from_snapshot


def _csp_to_enter_payload(result: cspentry.CspEntry, ticker: str | None = None) -> dict[str, Any]:
    """One ticker's CSP TO ENTER, as every table, card and tooltip reads it
    (by ticker, from the payload's top-level ``csp_to_enter`` map).
    ``recommended_strike`` is ``None`` unless a put qualified; ``label`` is
    then what to show instead (NO QUALIFYING CSP). ``card`` is the tooltip
    (``cspentry.tooltip_card``, already formatted) and ``reason`` its
    one-line "why", both built from this same result -- the frontend only
    displays them, it never recomputes."""
    pick, zone = result.pick, result.zone
    return {
        "status": result.status,
        "label": cspentry.STATUS_LABELS.get(result.status),
        "recommended_strike": _money(result.strike),
        # Cash one contract at that strike ties up (strike x 100), the same
        # collateral definition as an open CSP; None with no strike.
        "collateral_per_contract": (
            _money(result.strike * OPTION_MULTIPLIER) if result.strike is not None else None
        ),
        "current_price": _money(result.current_price),
        "expiry": _iso(result.expiry),
        "days_to_expiry": result.days_to_expiry,
        # False: nothing was listed 30-45 days out, so the closest to 35 was used.
        "expiry_in_window": result.expiry_in_window,
        "support_zone": {"low": _money(zone.low), "high": _money(zone.high)} if zone else None,
        "support_score": round(zone.score, 1) if zone else None,
        "support_levels": [_money(low) for low in zone.touch_lows] if zone else [],
        "support_distance_pct": (
            round(result.zone_distance_pct, 2) if result.zone_distance_pct is not None else None
        ),
        # The historical evidence behind the zone's score (a relative 0-100
        # ranking, never a probability): its swing lows, when they were, how
        # long since the last, the average bounce and close-through episodes.
        "support_evidence": (
            {
                "touches": zone.touches,
                "touch_days": [_iso(day) for day in zone.touch_days],
                "sessions_since_last_touch": zone.sessions_since_last_touch,
                "avg_bounce_pct": round(zone.avg_bounce_pct, 2),
                "breaks": zone.breaks,
                "moving_averages_near": list(zone.moving_averages_near),
            }
            if zone
            else None
        ),
        "zone_position": pick.zone_position if pick else None,
        "delta": round(pick.delta, 4) if pick else None,
        # The ranking's target, versus the hard limits a put must sit inside.
        "delta_target": cspentry.TARGET_DELTA,
        "delta_allowed_range": list(cspentry.ACCEPTABLE_DELTA_RANGE),
        "bid": pick.bid if pick else None,
        "ask": pick.ask if pick else None,
        "open_interest": pick.open_interest if pick else None,
        "option_volume": pick.volume if pick else None,
        "premium": round(pick.mid_premium, 4) if pick else None,  # per share, bid/ask mid
        "net_premium": round(pick.net_premium, 4) if pick else None,  # per share, after the fee
        "net_premium_per_contract": _money(pick.net_premium * OPTION_MULTIPLIER) if pick else None,
        # A screening figure (net premium / collateral, annualized), not an
        # expected or guaranteed yearly return.
        "annualized_roi_pct": round(pick.annualized_return_pct, 2) if pick else None,
        "effective_purchase_price": _money(pick.effective_purchase_price) if pick else None,
        "effective_discount_pct": round(pick.effective_discount_pct, 2) if pick else None,
        "downside_to_strike_pct": round(pick.downside_to_strike_pct, 2) if pick else None,
        "recommendation_score": round(pick.score, 1) if pick else None,
        "reason": result.reason,
        "limitations": list(result.support.limitations) if result.support else [],
        "card": cspentry.tooltip_card(result, ticker),
        # Advice for every qualifying put against the chosen support zone
        # (cspentry.candidate_guidance): context, never a ranking input.
        "support_guidance": [
            {"strike": item.strike, "position": item.position, "label": item.label, "text": item.text}
            for item in (cspentry.candidate_guidance(result, candidate) for candidate in result.candidates)
            if item is not None
        ],
        "quotes_as_of": _iso_dt(result.quotes_as_of),
        "chain_fetched_at": _iso_dt(result.fetched_at),
        "calculated_at": _iso_dt(result.calculated_at),
        # False when a market input was unavailable (price, history, listed
        # expirations, the chain); the result is then NO QUALIFYING CSP for
        # lack of data, not because every put failed the rules.
        "market_data_complete": not result.market_data_missing,
    }


def _profit_target_payload(
    result: profittarget.ProfitTarget, resistance: profittarget.Resistance
) -> dict[str, Any]:
    zone = result.resistance
    return {
        "profit_target": result.target,
        "minimum_exit": result.minimum_exit,
        "profit_target_explanation": result.explanation,
        "profit_target_source": result.source,
        "profit_target_resistance": (
            {
                "low": _money(zone.low),
                "high": _money(zone.high),
                "score": round(zone.score, 1),
                "touches": zone.touches,
                "last_touch": _iso(zone.touch_days[-1]),
                "as_of": _iso(resistance.last_close_day),
            }
            if zone is not None
            else None
        ),
        "profit_target_status": result.status,
        "profit_target_tone": result.tone,
        "profit_target_next_step": result.next_step,
    }


_PROFIT_TARGET_FIELDS = tuple(
    _profit_target_payload(
        profittarget.ProfitTarget(profittarget.STATUS_NO_SHARES), profittarget.Resistance()
    )
)


def _profit_target_fields(wheel: dict[str, Any] | None) -> dict[str, Any]:
    """The wheel's Profit Target fields, copied onto a table row as they are."""
    return {key: (wheel or {}).get(key) for key in _PROFIT_TARGET_FIELDS}


def wheel_target_gap_pct(
    wheel: dict[str, Any], csp_to_enter: dict[str, Any] | None, last_close: float | None
) -> float | None:
    """Gap to Target, %: (phase target - last price) / last price. The
    target is Profit Target in the CC phase and the ticker's CSP TO ENTER
    strike in the CSP phase; ``None`` when either side is unknown."""
    if wheel.get("wheel_phase") == "cc":
        target = wheel.get("profit_target")
    else:
        target = (csp_to_enter or {}).get("recommended_strike")
    if target is None or not last_close:
        return None
    return round(100.0 * (target - last_close) / last_close, 2)


def open_wheel_pl_rows(wheels: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per currently open wheel for the Dashboard's Open wheel P/L
    chart, copied from its Trade Log entry (``_trade_log_entry``), so the
    figures are the same ones the Trade Log shows -- nothing is recomputed.

    Open wheel = ``is_wheel and is_open``, the same rule as the Wheel price
    targets banner; directional and buy-and-hold cycles are left out.
    ``option_pl + holding_pl == mark_to_market_pl`` holds exactly (see
    ``_trade_log_entry``). A wheel holding shares with no price has
    ``holding_pl``/``mark_to_market_pl`` None and sorts last. Otherwise the
    best total comes first; ties break on ticker, then ``cycle_id``, so the
    order never depends on input order. ``account_id`` is set only in the
    Combined view, where each wheel came from one account.
    """
    rows = [
        {
            "cycle_id": wheel["cycle_id"],
            "account_id": wheel.get("account_id"),
            "underlying": wheel["underlying"],
            "name": wheel.get("name"),
            "option_pl": wheel.get("option_mtm_pl"),
            "holding_pl": wheel.get("holding_mtm_pl"),
            "mark_to_market_pl": wheel.get("mark_to_market_pl"),
            "open_option_pl_marked": wheel.get("open_option_pl_marked"),
        }
        for wheel in wheels
        if wheel.get("is_wheel") and wheel.get("is_open")
    ]
    rows.sort(
        key=lambda row: (
            row["mark_to_market_pl"] is None,
            -(row["mark_to_market_pl"] or 0.0),
            row["underlying"],
            row["cycle_id"],
        )
    )
    return rows


def _short_date(iso: str) -> str:
    day = date.fromisoformat(iso)
    return f"{day:%b} {day.day}, {day.year}"


def _break_even_row_description(row: dict[str, Any]) -> str:
    """One plain-English line saying what a ledger row was, for the Break-even
    chart's tooltip: contracts, strike, expiry and fill price for an option,
    share count and price for a stock row."""
    quantity = row.get("quantity")
    price = row.get("price")
    if row["type"] == "Dividend":
        return "Dividend paid on shares held"
    if row["type"] == DIVIDEND_CHARGE_TYPE:
        return "Tax or ADR fee taken from a dividend"
    if row["type"] in _SHARE_ROW_TYPES:
        shares = f"{quantity:g} shares" if quantity is not None else "Shares"
        return f"{shares} at ${price:,.2f}" if price is not None else shares
    parts = []
    if quantity is not None:
        code = row.get("type_code")
        noun = "contract" if quantity == 1 else "contracts"
        parts.append(f"{quantity:g} {code + ' ' if code else ''}{noun}")
    if row.get("strike") is not None:
        parts.append(f"${row['strike']:,.2f} strike")
    if row.get("expiration"):
        parts.append(f"expires {_short_date(row['expiration'])}")
    if price is not None:
        parts.append(f"at ${price:,.2f} per share")
    return ", ".join(parts) or row["type"]


def _break_even_history(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The Break-even chart's series: one point per ledger date, from the
    first date the wheel held a whole share onward.

    Reads only the ledger's own ``running_break_even`` column (already pinned
    to the Wheel Breakeven on its last share-holding row), so
    the chart can never disagree with the table or the summary. A date's
    ``break_even`` is the value after its LAST row: several fills on one day
    make one step, not several points with the same date label. Each fill
    keeps its own before/after break-even and cash flow under
    ``transactions`` so the tooltip can still show what each one did.
    ``break_even`` is None for a date that ended holding under a whole share
    (the line breaks there). Earlier steps are cash-flow figures, since a past
    date's open options cannot be valued; the last share-holding step is the
    Wheel Breakeven, the same number the summary shows."""
    first_date = next((row["date"] for row in rows if row.get("running_break_even") is not None), None)
    if first_date is None:
        return []
    history: list[dict[str, Any]] = []
    previous_break_even: float | None = None
    for row in rows:
        after = row.get("running_break_even")
        before = previous_break_even
        previous_break_even = after
        # Rows before the first share-holding date have no break-even; their
        # cash is already inside the first point's value. Every row of that
        # first date is kept, so its tooltip lists the whole day.
        if row["date"] < first_date:
            continue
        if not history or history[-1]["date"] != row["date"]:
            history.append(
                {
                    "date": row["date"],
                    "break_even_before": before,
                    "break_even": after,
                    "net_cash_flow": 0.0,
                    "transactions": [],
                }
            )
        point = history[-1]
        point["break_even"] = after
        point["net_cash_flow"] = _money(point["net_cash_flow"] + (row.get("net_cash_flow") or 0.0))
        point["transactions"].append(
            {
                "sequence": len(point["transactions"]) + 1,
                "type": row["type"],
                "description": _break_even_row_description(row),
                "net_cash_flow": row.get("net_cash_flow"),
                "break_even_before": before,
                "break_even_after": after,
            }
        )
    return history


def _untracked_unrealized_pl(
    untracked_shares: float, untracked_cost_per_share: float | None, current_price: float | None
) -> float | None:
    """Mark-to-market P&L of the untracked shares, at the broker's average cost.

    0.0 when they have no cost on file (they can't be valued, so they stay out
    as before), None when they have a cost but no price to mark them at."""
    if untracked_shares <= 1e-9 or untracked_cost_per_share is None:
        return 0.0
    if current_price is None:
        return None
    return untracked_shares * (current_price - untracked_cost_per_share)


def _wheel_breakeven(cash_flow_price: float | None, liquidation_price: float | None) -> float | None:
    """The price the whole wheel must reach to be profitable under both views:
    open options expire worthless (cash-flow) and everything closes today
    (liquidation). Each is a $0 price on the same shares, and P&L rises one
    share's worth per dollar, so the higher of the two is the lowest price that
    clears both. A missing figure (no shares, or a figure <= 0 set to None)
    places no constraint."""
    known = [price for price in (cash_flow_price, liquidation_price) if price is not None]
    return max(known) if known else None


def _trade_log_entry(
    cycle: Cycle,
    transactions: Sequence[Transaction],
    through: date,
    *,
    name: str | None,
    dividend_allocations: Sequence[DividendAllocation],
    dividends: float,
    current_price: float | None = None,
    also_tickers: frozenset[str] | set[str] = frozenset(),
    metrics_cache: dict[tuple[str, date, float | None, float], Any] | None = None,
    option_mark_prices: dict[str, float] | None = None,
    untracked_shares: float = 0.0,
    untracked_cost_per_share: float | None = None,
    exit_chain: ccexit.ExitChain | None = None,
    resistance: profittarget.Resistance | None = None,
    calculated_at: datetime | None = None,
    cc_exit_fees: ccexit.FeeModel | None = None,
) -> dict[str, Any]:
    """``untracked_shares``: real shares the broker reports on this wheel's
    ticker beyond what its own lots trace (bought before the oldest loaded
    export, see ``Dashboard._untracked_shares_by_cycle``). They always count
    toward the wheel's phase -- it's holding stock and writing calls.

    ``untracked_cost_per_share``: the broker's own average cost for the
    ticker (``Dashboard._untracked_cost_per_share``), the only cost on
    file for those shares. When given, the untracked shares join cost basis,
    break-even price and Profit Target at that cost, flagged in the payload
    as ``untracked_cost_per_share`` so the UI can say where it came from.
    They stay out of the per-lot position breakeven (it averages the
    tracked lots' own break-evens) and out of mark-to-market P&L, whose stock
    leg is the engine's own, lot-by-lot figure.

    ``exit_chain``: the option chain CC TO EXIT is chosen from
    (``Dashboard._cc_exit_chains``); ``None`` when this wheel needs none."""
    metrics = _cached_cycle_metrics(
        metrics_cache,
        cycle,
        through,
        current_price=current_price,
        dividends=dividends,
        option_mark_prices=option_mark_prices,
    )

    dividend_row_ids = {allocation.row.row_id for allocation in dividend_allocations}

    # A cycle holding no shares right now -- the fallback when a share-acquiring
    # row can't be matched to its own lot below.
    share_flat = sum(lot.remaining for lot in cycle.share_lots) <= 1e-9

    # Per-lot "is this row's stock gone?" -- a share-acquiring row (Buy Shares,
    # Shares Assigned) is greyed once *its own* lot is fully disposed, not only
    # once the whole cycle goes flat. A cycle that bought, sold, then bought
    # again still holds shares (share_flat is False), but the first purchase's
    # row should still read as settled. Keyed by (acquired date, lot size); when
    # two lots share a key the row greys only once *all* of them are gone (a
    # rare same-day, same-size pair the raw ledger can't tell apart anyway).
    def _disposed_index(source: str) -> dict[tuple[date, float], bool]:
        by_key: dict[tuple[date, float], list[float]] = {}
        for lot in cycle.share_lots:
            if lot.source == source:
                by_key.setdefault((lot.acquired, round(lot.shares, 4)), []).append(lot.remaining)
        return {key: all(r <= 1e-9 for r in remaining) for key, remaining in by_key.items()}

    _purchase_disposed = _disposed_index(FROM_PURCHASE)
    _assignment_disposed = _disposed_index(FROM_PUT_ASSIGNMENT)

    def _acquire_row_settled(disposed: dict[tuple[date, float], bool], when: date, shares: float) -> bool:
        return disposed.get((when, round(abs(shares), 4)), share_flat)

    def _assignment_settled(assignment) -> bool:
        if assignment.direction == "DISPOSE":
            return True  # a call-away / sale is complete on arrival
        return _acquire_row_settled(_assignment_disposed, assignment.date, assignment.shares)

    def _stock_or_dividend_settled(t: Transaction) -> bool:
        if t.row_id in dividend_row_ids or t.action == SELL_STOCK:
            return True  # cash received / a sale is complete on arrival
        return _acquire_row_settled(_purchase_disposed, t.event_date, t.contracts)

    # Every option row comes from the engine's own legs/closes -- exact
    # cycle_id attribution, no date-boundary ambiguity, and a single BTC that
    # FIFO-closes two separately-opened lots at once becomes two rows, one
    # per lot, each with its own Return %/Result rather than one row
    # blending both (see _trade_log_engine_rows). `chain_of` is computed once
    # here and shared by those rows and open_chain_credits below, so the
    # ledger and the Roll rate summary can never disagree about which chain
    # a leg belongs to.
    chain_of, open_chain_credits = _roll_chain_membership(cycle)
    rows = _trade_log_engine_rows(cycle, chain_of)
    # Every leg this wheel ever had -- not just the ones a roll touched --
    # stamped with the same chain_id/chain_status the ledger rows above
    # carry, so the Wheel timeline chart can draw the whole history (shares
    # and every option leg) and still color/connect the rolled ones
    # consistently with the rest of the page.
    timeline_legs = leg_rows(cycle)
    for leg in timeline_legs:
        leg["chain_id"], leg["chain_status"] = chain_of.get(leg["leg_id"], (None, None))
    # A broker export that carries the equity leg already yields a real
    # Buy/Sell Shares row below; only the synthesized legs need adding here.
    rows += [
        _trade_log_assignment_row(a, is_settled=_assignment_settled(a))
        for a in cycle.assignments
        if a.synthetic
    ]
    end = cycle.end_date or through
    # Shares and dividends are not engine structures, so the leg/close/
    # assignment derivation above misses them -- pulled from the raw ledger
    # by the same underlying + inclusive-window rule as everything else.
    # Fees/commission are combined here too (into Fees), matching every
    # option row above -- a column that's only ever populated on some rows
    # would be more confusing than informative.
    # Dividend rows are the ones metrics.dividend_allocations_by_cycle gave
    # this wheel, each showing only the wheel's part (the same amounts its
    # `dividends` total adds up), not a date filter: one paid after the wheel
    # sold its shares still belongs here, and one paid partly on shares held
    # outside the wheel shows only the wheel's part.
    share_rows = [
        t
        for t in transactions
        if (t.underlying == cycle.underlying or t.underlying in also_tickers)
        and cycle.start_date <= t.event_date <= end
        and t.action in (BUY_STOCK, SELL_STOCK)
        and t.row_id not in dividend_row_ids
    ]
    rows += [
        {
            **_trade_log_raw_row(t, _trade_log_txn_type(t, dividend_row_ids), is_settled=_stock_or_dividend_settled(t)),
            "fees": _money(t.total_fees),
            "commission": None,
        }
        for t in share_rows
    ]
    rows += [
        {
            **_trade_log_raw_row(
                allocation.row,
                _trade_log_txn_type(allocation.row, dividend_row_ids),
                is_settled=_stock_or_dividend_settled(allocation.row),
            ),
            "fees": _money(allocation.row.total_fees),
            "commission": None,
            "net_cash_flow": _money(allocation.amount),
            "dividend_split": _dividend_split_payload(allocation),
        }
        for allocation in dividend_allocations
    ]
    attribution_note = (
        "The Fees column adds the broker's commission and its fees together. If one broker "
        "order closed contracts that were opened at different times, each of those groups "
        "gets its own row here rather than one row for the whole order, and each row shows "
        "only its own money."
    )

    rows.sort(key=lambda row: row.pop("_sort"))
    untracked_costed = untracked_shares > 1e-9 and untracked_cost_per_share is not None
    # Shares already held before the oldest loaded export (`untracked_shares`,
    # costed at the broker's average) have no buy row to replay, so the
    # running break-even below starts out holding them, as if bought at that
    # cost when the wheel began. Pre-history shares this wheel later sold or
    # had called away (synthesized PRE_HISTORY lots, disposed at once) were
    # held at the start too, so they're added back here and leave again on
    # their own sale rows, ending exactly at today's untracked count. Their
    # true cost is unknown; the broker average stands in for it, which only
    # touches the rows before such a sale (the last row is pinned below).
    opening_shares = 0.0
    if untracked_costed:
        opening_shares = untracked_shares + sum(
            lot.shares - lot.remaining for lot in cycle.share_lots if lot.source == FROM_PRE_HISTORY
        )
    opening_cost = opening_shares * untracked_cost_per_share if opening_shares else 0.0
    running = 0.0
    shares_running = opening_shares
    shares_added = 0.0
    last_break_even_idx = None
    # FIFO cost-basis replay, mirroring the engine's own _sell_shares_fifo: a
    # queue of [remaining, basis_price] lots in acquisition order, so a running
    # "cost basis of shares held right now" can build up (and step down on a
    # sale/call-away) the same way the summary's cost_basis does from
    # cycle.share_lots -- just recomputed at every row instead of only today.
    # An unpriced acquisition (basis_price None) tracks its shares for the
    # count but is excluded from the weighted average, same as an unknown-
    # basis lot is excluded from the summary's cost_basis.
    lot_queue: list[list[float | None]] = (
        [[opening_shares, untracked_cost_per_share]] if opening_shares else []
    )
    # Dates whose share-buying row the replay below has already reached.
    share_arrival_dates: set[str] = set()
    # Per row: the option fills later on the same day (rows are in ledger
    # order), so a row's lot break-even counts its own fill and earlier ones
    # only -- not calls sold further down that day's rows.
    later_same_day_fills: list[frozenset] = [frozenset()] * len(rows)
    fills_after: dict[str, set] = {}
    for idx in range(len(rows) - 1, -1, -1):
        day_fills = fills_after.setdefault(rows[idx]["date"], set())
        later_same_day_fills[idx] = frozenset(day_fills)
        if rows[idx].get("_fill") is not None:
            day_fills.add(rows[idx]["_fill"])
    for row in rows:
        row.pop("_fill", None)
    for idx, row in enumerate(rows):
        running += row.get("net_cash_flow") or 0.0
        row["running_cash_flow"] = _money(running)
        if row["type"] in _SHARE_ROW_TYPES:
            qty = row.get("signed_quantity") or 0.0
            shares_running += qty
            if qty > 0:
                shares_added += qty
                # Cost per share as the engine's lot holds it: the row's own
                # cash (fees included, exact fill), Price only without one.
                cash = row.get("net_cash_flow")
                lot_queue.append([qty, abs(cash) / qty if cash else row.get("price")])
                share_arrival_dates.add(row["date"])
            elif qty < 0:
                to_remove = -qty
                while to_remove > 1e-9 and lot_queue:
                    lot_remaining, lot_price = lot_queue[0]
                    take = min(lot_remaining, to_remove)
                    lot_queue[0][0] -= take
                    to_remove -= take
                    if lot_queue[0][0] <= 1e-9:
                        lot_queue.pop(0)
        known_lots = [(r, p) for r, p in lot_queue if p is not None and r > 1e-9]
        known_shares = sum(r for r, _ in known_lots)
        running_cost_basis = (
            sum(r * p for r, p in known_lots) / known_shares if known_shares > 1e-9 else None
        )
        row["running_cost_basis"] = _money(running_cost_basis)
        # Break-even after this fill: the price at which, if every share on the
        # book right now were sold, the campaign's cash (premium in/out, share
        # cost, sales, dividends -- the Cumulative cash flow column) would net to
        # $0. That is just -Cumulative cash flow / shares held: any open option
        # premium sitting in the cash total is exactly offset by valuing those
        # legs at expiry, and the raw share cost cancels the tax-lot basis term,
        # so this collapses out of the same identity `break_even_price` is built
        # from below -- and the last share-holding row is snapped to that summary
        # figure once it is known (see below). A dash while the wheel holds under
        # a whole share: a break-even on fractional DRIP dust is meaningless and
        # divides a tiny denominator into noise.
        if shares_running >= 1.0 - 1e-9:
            # `opening_cost`: the opening shares' cost, which no cash row carries.
            row_be = (opening_cost - running) / shares_running
            # <= 0 means premium/gains already banked exceed what's still held
            # -- there is no price left to reach (an insight covers it), not a
            # negative stock price. Same guard the summary's break_even_price
            # already applies; this row-level figure never had it.
            row["running_break_even"] = _money(row_be) if row_be > 0 else None
            # Minimum exit as of this row, from the same three costs as the
            # summary's minimum_exit. Never Profit Target itself: the past
            # resistance it adds belongs to today, not to this row's date.
            # The queue is oldest first, so pre-history shares lead it.
            sold_so_far = opening_shares + shares_added - shares_running
            opening_left = max(0.0, opening_shares - sold_so_far)
            lot_be = _lot_break_even_on(
                cycle,
                date.fromisoformat(row["date"]),
                untracked_shares,
                same_day_lots_arrived=row["date"] in share_arrival_dates,
                later_same_day_fills=later_same_day_fills[idx],
                opening_shares_left=opening_left,
                opening_cost_per_share=untracked_cost_per_share,
            )
            row["running_lot_break_even"] = _money(lot_be)
            row["running_minimum_exit"] = profittarget.minimum_exit(running_cost_basis, lot_be, row_be)
            last_break_even_idx = idx
        else:
            row["running_break_even"] = None
            row["running_lot_break_even"] = None
            row["running_minimum_exit"] = None

    held_lots = [lot for lot in cycle.share_lots if lot.remaining > 1e-9]
    known = [lot for lot in held_lots if lot.basis_known and lot.basis_per_share is not None]
    shares_held = sum(lot.remaining for lot in held_lots)
    # Shares with a cost on file: the known-basis lots, plus untracked shares
    # at the broker's average cost when there is one.
    costed_qty = sum(lot.remaining for lot in known) + (untracked_shares if untracked_costed else 0.0)
    costed_total = sum(lot.basis_per_share * lot.remaining for lot in known) + (
        untracked_shares * untracked_cost_per_share if untracked_costed else 0.0
    )
    cost_basis = costed_total / costed_qty if costed_qty > 1e-9 else None
    # Every share the break-even price is spread over: all tracked lots (an
    # unknown-basis one is carried at the known lots' average, as before)
    # plus untracked shares once they have a cost.
    break_even_shares = shares_held + (untracked_shares if untracked_costed else 0.0)
    lot_credit = lot_option_credit(cycle, untracked_shares=untracked_shares)
    break_even_lots = [
        (lot.remaining, net_adjusted_cost_basis(cycle, lot, credit=lot_credit))
        for lot in held_lots
    ]
    break_even_lots = [(qty, value) for qty, value in break_even_lots if value is not None]
    break_even = (
        sum(qty * value for qty, value in break_even_lots) / sum(qty for qty, value in break_even_lots)
        if break_even_lots
        else None
    )
    # The engine's exact total (every leg's opening and closing fees, every
    # share purchase's and sale's), the same figure the account totals add up.
    # Not the sum of the ledger rows' Fees cells: a broker order that closed
    # contracts opened at different times is split into one row per group,
    # each with its share of the fee rounded to the cent, so those cells can
    # sum a cent or two away from what was actually charged.
    total_fees_commissions = metrics.fees

    # P&L per day a position was actually held: total realized P&L of every
    # completed open->close leg (roll segments included) over the sum of their
    # holding days. Open legs have no finished pair yet. Each leg is floored
    # at 1 day (never 0): a same-day open+close round trip still held capital
    # for part of a day, and letting it contribute 0 would inflate this ratio
    # for free instead of diluting it -- so total_days_held can run higher
    # than the naive sum of (close date - open date) across legs whenever one
    # of them was a same-day round trip.
    closed_legs = [leg for leg in cycle.legs if not leg.is_open]
    leg_days = [max(1, leg.days_held or 0) for leg in closed_legs]
    closed_leg_pl = sum(leg.realized_pl for leg in closed_legs)
    total_days_held = sum(leg_days)
    pl_per_day_held = closed_leg_pl / total_days_held if total_days_held else None
    open_roll_chains_count = len(open_chain_credits)

    # A lone directional/long-only cycle keeps its real P&L below but is not
    # running the wheel, so the wheel-framed ratios are withheld -- see
    # Cycle.is_wheel. (annualized_wheel_roc_pct / roi_on_avg_wheel_pct /
    # win_rate_pct already come back None from cycle_metrics; these two are
    # derived here, so they're nulled here.)
    if not cycle.is_wheel:
        pl_per_day_held = None

    # Open option legs are valued at expiry for break-even/profit-target
    # purposes (`option_open_premium`: a long put's whole debit is a loss, a
    # short call's whole credit a gain, remaining time value never marked) --
    # deliberately conservative and deliberately *not* reactive to today's
    # option price, so those two stay fixed lines the stock can actually
    # close in on (see profit_target below).
    open_option_pl_at_expiry = metrics.option_open_premium
    non_stock_pl = metrics.option_realized_pl + metrics.stock_realized_pl + dividends + open_option_pl_at_expiry
    # Untracked shares join the stock leg at the broker's average cost, so mark-to-
    # market P&L covers every share the break-evens cover. Unknown when any of them
    # has a cost but no price, or a tracked share has no price.
    untracked_unrealized = _untracked_unrealized_pl(untracked_shares, untracked_cost_per_share, current_price)
    stock_unrealized = (
        None
        if (shares_held > 1e-9 and metrics.stock_unrealized_pl is None) or untracked_unrealized is None
        else (metrics.stock_unrealized_pl or 0.0) + untracked_unrealized
    )
    # Where the campaign really stands right now, vs both the realized-only
    # figure and the conservative break-even above: each open leg is priced
    # at its actual current cost to close (`option_open_pl`, from a broker
    # Positions snapshot's Last price -- see OptionLeg.unrealized_pl), which
    # matters a lot once a short put/call is ITM and would cost real money to
    # buy back. A leg with no live mark on hand still falls back to the
    # expiry valuation, leg by leg. `stock_unrealized_pl` marks held shares to
    # the latest close (None when there is no price / no shares).
    #
    # Split into where the money came from (the Dashboard's Open wheel P/L
    # chart stacks these two):
    #   option_mtm_pl  = realized option P&L + open options marked (hedges included)
    #   holding_mtm_pl = realized share P&L + dividends + held shares marked
    # Each part is rounded to the cent first and the total is their sum, so
    # option_mtm_pl + holding_mtm_pl == mark_to_market_pl exactly, on every
    # surface. Unpriced held shares leave both the holding part and the total
    # unknown (None), never a partial total.
    option_mtm_pl = _money(metrics.option_realized_pl + metrics.option_open_pl)
    holding_mtm_pl = (
        None
        if shares_held > 1e-9 and stock_unrealized is None
        else _money(metrics.stock_realized_pl + dividends + (stock_unrealized or 0.0))
    )
    mark_to_market_pl = None if holding_mtm_pl is None else _money(option_mtm_pl + holding_mtm_pl)
    # The stock price at which the whole campaign nets to $0: raw cost of the
    # shares still held, less every other dollar the campaign has banked or paid.
    # <= 0 means the premium/profit already banked exceeds the share cost -- there
    # is no "price to reach", so it is reported as None (an insight covers it).
    break_even_price = (
        cost_basis - non_stock_pl / break_even_shares
        if break_even_shares > 1e-9 and cost_basis is not None
        else None
    )
    if break_even_price is not None and break_even_price <= 0:
        break_even_price = None

    # Two break-evens, kept apart because they answer different questions:
    #   break_even_price (cash-flow): open options valued at expiry, i.e. every
    #     open premium kept -- the fixed line the chart's history is built on.
    #   liquidation_break_even_price: the share price at which closing
    #     everything today (open options bought back at their current mark,
    #     every share sold) nets to $0 -- exactly where mark_to_market_pl = 0.
    # It spreads over the same shares mark_to_market_pl marks: known-cost lots
    # plus untracked shares at the broker's average cost (costed_qty /
    # costed_total, the same cost basis as above), so (price -
    # liquidation_break_even_price) x liquidation_break_even_shares ==
    # mark_to_market_pl before cent rounding. An estimate whenever an open leg
    # had no price (open_option_pl_marked).
    liquidation_break_even_shares = costed_qty
    liquidation_break_even_price = (
        (
            costed_total
            - (metrics.option_realized_pl + metrics.option_open_pl + metrics.stock_realized_pl + dividends)
        )
        / liquidation_break_even_shares
        if liquidation_break_even_shares > 1e-9
        else None
    )
    if liquidation_break_even_price is not None and liquidation_break_even_price <= 0:
        liquidation_break_even_price = None
    # Wheel Breakeven: the higher of the two (see _wheel_breakeven). Drives the
    # Wheel Breakeven column, CC TO EXIT's underwater switch and Profit Target.
    wheel_breakeven_price = _wheel_breakeven(break_even_price, liquidation_break_even_price)

    # Two distinct, phase-gated concepts -- never blended into one number:
    #   wheel_phase == "cc"  (holding shares): profit_target
    #     (wheel/profittarget.py) -- the costs or the nearest past resistance,
    #     whichever is higher, never today's price itself.
    #   wheel_phase == "csp" (no shares yet): the next step is a fresh put;
    #     its strike is CSP TO ENTER, a per-ticker figure (wheel/cspentry.py)
    #     read from the payload's top-level ``csp_to_enter`` map, not stored
    #     on the wheel.
    # The phase follows every share really held, untracked ones included; the
    # targets can still only be anchored to the tracked shares' known cost.
    # CC TO EXIT (below) is separate again: the next call's strike for the
    # uncovered shares alone, never this whole-position cost or break-even.
    wheel_phase = None
    holding_shares = shares_held + untracked_shares > 1e-9
    cc_exit = ccexit.calculate_cc_to_exit(
        share_blocks=_cc_exit_share_blocks(
            cycle, untracked_shares, untracked_cost_per_share if untracked_costed else None, lot_credit
        ),
        covered_shares=_open_covered_call_shares(cycle),
        current_price=current_price,
        expiry=exit_chain.expiry if exit_chain else None,
        today=exit_chain.today if exit_chain else through,
        calls=exit_chain.calls if exit_chain else None,
        chain_unavailable_reason=exit_chain.unavailable_reason if exit_chain else None,
        risk_free_rate=DIRECTIONAL_RISK_FREE_RATE_ASSUMPTION,
        quotes_as_of=exit_chain.quotes_as_of if exit_chain else None,
        fetched_at=exit_chain.fetched_at if exit_chain else None,
        calculated_at=calculated_at,
        fees=cc_exit_fees or ccexit.FeeModel(),
        resistance=exit_chain.resistance if exit_chain else None,
        position_breakeven=wheel_breakeven_price,
    )
    if holding_shares:
        wheel_phase = "cc"
    elif current_price is not None:
        wheel_phase = "csp"
    target_break_even = profittarget.breakeven_over_same_shares(
        break_even,
        sum(qty for qty, _ in break_even_lots),
        untracked_shares if untracked_costed else 0.0,
        untracked_cost_per_share,
        lot_credit.untracked,
    )
    resistance = resistance or profittarget.Resistance()
    target = profittarget.calculate_profit_target(
        holding_shares=holding_shares,
        cost_basis=cost_basis,
        breakeven=target_break_even,
        wheel_breakeven=wheel_breakeven_price,
        resistance=resistance,
        current_price=current_price,
        profit_now=mark_to_market_pl,
        cc_exit=cc_exit,
        open_call_strikes=[
            leg.strike for leg in cycle.legs if leg.is_open and leg.side == SHORT and leg.strategy == COVERED_CALL
        ],
        # Said only when it matters: the figure then differs from the
        # Breakeven column, which covers the tracked shares alone.
        breakeven_covers_older_shares=untracked_costed and _money(target_break_even) != _money(break_even),
    )
    profit_target = target.target

    # If the wheel still holds shares, pin the last share-holding row of the
    # ledger exactly to the summary's Break-even price. The running figure above
    # is a per-row sum of already cent-rounded cash flows, so after dozens of
    # fills it can sit a cent or two off the engine's own realized-P&L math; the
    # progression down the column stays useful, but its final value should read
    # back as the number in the summary. When that summary value is withheld
    # (an unknown-basis PRE_HISTORY lot, or premium banked already past the share
    # cost) the row follows it to a dash. A wheel that is flat now keeps its
    # earlier rows untouched -- they are the historical progression, and the
    # summary's dash is only about the present.
    if last_break_even_idx is not None and break_even_shares > 1e-9:
        rows[last_break_even_idx]["running_break_even"] = _money(wheel_breakeven_price)
        rows[last_break_even_idx]["running_minimum_exit"] = target.minimum_exit
        rows[last_break_even_idx]["running_cost_basis"] = _money(cost_basis)

    dollars_to_break_even = (
        break_even_shares * (wheel_breakeven_price - current_price)
        if wheel_breakeven_price is not None and current_price is not None
        else None
    )
    # The same gaps per share and for the whole position, for the Break-even
    # chart's readout. Positive = the price still has to rise that much; both
    # totals use the shares break_even_price is spread over, so
    # per-share gap x break_even_shares == the total (before cent rounding).
    break_even_gap_per_share = (
        wheel_breakeven_price - current_price
        if wheel_breakeven_price is not None and current_price is not None
        else None
    )
    profit_target_gap_per_share = (
        profit_target - current_price if profit_target is not None and current_price is not None else None
    )
    dollars_to_profit_target = (
        break_even_shares * profit_target_gap_per_share if profit_target_gap_per_share is not None else None
    )

    # A waterfall from gross premium sold down to where the wheel stands now.
    # Each `step` floats on the previous `running`; the two `anchor` rows are
    # subtotals pinned at 0. The steps provably sum: premium + short-close cash
    # + hedge P&L = option realized P&L; + stock realized + dividends + open
    # options + shares unrealized = mark-to-market P&L.
    pl_bridge: list[dict[str, Any]] = []
    _run = 0.0

    def _step(label: str, delta: float) -> None:
        nonlocal _run
        _run += delta
        pl_bridge.append({"label": label, "delta": _money(delta), "running": _money(_run), "kind": "step"})

    def _anchor(label: str, kind: str) -> None:
        pl_bridge.append({"label": label, "delta": None, "running": _money(_run), "kind": kind})

    # Wheel book (unpaired CSPs + covered calls): realized = premium sold +
    # bought back - premium still riding on open legs (the open legs come back
    # below, marked to market). Spreads and hedges are their own books.
    wheel_book = metrics.option_books[WHEEL_BOOK]
    # "Wheel premium sold", not "Premium sold": spread premium is in its own
    # step, so this is less than the Premium sold card whenever spreads exist.
    _step("Wheel premium sold", wheel_book["premium_sold"])
    if wheel_book["bought_back"]:
        _step("Bought back", wheel_book["bought_back"])
    if wheel_book["open_premium"]:
        _step("Premium on open options", -wheel_book["open_premium"])
    if metrics.spread_realized_pl:
        _step("Spread P&L", metrics.spread_realized_pl)
    if metrics.hedge_realized_pl:
        _step("Hedge P&L", metrics.hedge_realized_pl)
    _anchor("Option P&L", "subtotal")
    if metrics.stock_realized_pl:
        _step("Shares sold/away", metrics.stock_realized_pl)
    if dividends:
        _step("Dividends", dividends)
    if metrics.option_open_pl:
        _step(
            "Open options" if metrics.option_open_pl_marked else "Open options (est.)",
            metrics.option_open_pl,
        )
    shares_priced = not (shares_held > 1e-9 and stock_unrealized is None)
    if stock_unrealized:
        _step("Held shares P&L", stock_unrealized)
    _anchor("P&L now" if shares_priced else "P&L now (no price)", "total")

    return {
        "cycle_id": cycle.cycle_id,
        "underlying": cycle.underlying,
        "name": name,
        "status": cycle.status,
        "is_open": cycle.is_open,
        "is_wheel": cycle.is_wheel,
        "kind": cycle.kind,  # "wheel" | "directional" | "hold"
        "start_date": _iso(cycle.start_date),
        "end_date": _iso(cycle.end_date),
        "cost_basis_per_share": _money(cost_basis),
        "break_even_per_share": _money(break_even),
        "shares_held": round(shares_held, 4),
        "shares_untracked": round(untracked_shares, 4) if untracked_shares > 1e-6 else None,
        # The broker's average cost the untracked shares were costed at; None
        # when there are none, or the broker file has no cost for them.
        "untracked_cost_per_share": _money(untracked_cost_per_share) if untracked_costed else None,
        "open_contracts": round(sum(leg.remaining_contracts for leg in cycle.legs if leg.is_open), 4),
        "gross_premium_received": _money(metrics.premium_received),
        # The same short-leg credits before their opening commission + fees.
        "premium_sold_before_fees": _money(
            sum(book["premium_sold_before_fees"] for book in metrics.option_books.values())
        ),
        # Per book (wheel / spread / hedge): premium sold before and after
        # opening fees, buybacks, longs, realized and open P&L. Sums to the
        # totals above; see metrics.option_books.
        "option_books": _money_books(metrics.option_books),
        "option_realized_pl": _money(metrics.option_realized_pl),
        "stock_realized_pl": _money(metrics.stock_realized_pl),
        "net_realized_pl": _money(metrics.net_realized_pl),
        "stock_unrealized_pl": _money(stock_unrealized),
        "open_option_pl": _money(metrics.option_open_pl),
        "open_option_pl_marked": metrics.option_open_pl_marked,
        "mark_to_market_pl": mark_to_market_pl,
        "option_mtm_pl": option_mtm_pl,
        "holding_mtm_pl": holding_mtm_pl,
        "current_price": _money(current_price),
        "break_even_price": _money(break_even_price),
        "wheel_breakeven_price": _money(wheel_breakeven_price),
        "dollars_to_break_even": _money(dollars_to_break_even),
        "break_even_shares": round(break_even_shares, 4),
        "liquidation_break_even_price": _money(liquidation_break_even_price),
        "liquidation_break_even_shares": round(liquidation_break_even_shares, 4),
        # Positive = the price still has to rise this much for MTM P&L to reach $0.
        "liquidation_break_even_gap_per_share": _money(
            liquidation_break_even_price - current_price
            if liquidation_break_even_price is not None and current_price is not None
            else None
        ),
        "break_even_gap_per_share": _money(break_even_gap_per_share),
        "profit_target_gap_per_share": _money(profit_target_gap_per_share),
        "dollars_to_profit_target": _money(dollars_to_profit_target),
        # Break-even chart series (see _break_even_history) and the date its
        # last step runs to: today for an open wheel, its end for a closed one.
        "break_even_history": _break_even_history(rows),
        "break_even_history_through": _iso(end),
        "wheel_phase": wheel_phase,  # "cc" | "csp" | None -- current snapshot only
        **_profit_target_payload(target, resistance),
        "profit_target_cushion_pct": profittarget.PROFIT_TARGET_CUSHION_PCT,
        **_cc_exit_payload(cc_exit, cycle.underlying),
        "pl_bridge": pl_bridge,
        "insights": wheel_insights(
            cycle,
            metrics,
            current_price=current_price,
            cost_basis=cost_basis,
            dividends=dividends,
            break_even_price=wheel_breakeven_price,
            mark_to_market_pl=mark_to_market_pl,
            pre_history_cost_known=untracked_costed,
        ),
        "dividends": _money(dividends),
        "total_fees_commissions": _money(total_fees_commissions),
        "capital_committed_now": _money(metrics.current_collateral),
        "capital_estimated": cycle.capital_estimated,
        "days_active": metrics.days_active,
        "profit_per_day": _money(metrics.profit_per_day),
        "pl_per_day_held": _money(pl_per_day_held),
        "closed_leg_pl": _money(closed_leg_pl),
        "closed_leg_count": len(closed_legs),
        "total_days_held": total_days_held,
        "win_rate_pct": metrics.win_rate_pct,
        "wins": metrics.wins,
        "losses": metrics.losses,
        "roll_rate_pct": metrics.roll_rate_pct,
        "rolled_legs": metrics.rolled_legs,
        "rollable_legs": metrics.rollable_legs,
        "open_roll_credit": _money(metrics.open_roll_credit),
        "resolved_roll_wins": metrics.resolved_roll_wins,
        "resolved_roll_losses": metrics.resolved_roll_losses,
        "open_roll_chains": open_roll_chains_count,
        "open_chain_credits": open_chain_credits,
        # Every leg and share lot this wheel ever had, plus every same-day
        # roll and assignment -- everything the Wheel timeline chart needs
        # to draw the whole wheel (shares, every option leg, and the rolls
        # connecting one leg to the next) in one picture, independent of
        # the Dashboard's own date-filtered cycle list (see _cycle_payload,
        # which the Trade Log never reads: a wheel here must render end to
        # end even when it's outside the dashboard's current filter).
        "legs": timeline_legs,
        "share_lots": _share_lots_payload(cycle, untracked_shares=untracked_shares),
        "assignment_events": _assignment_events_payload(cycle),
        "roll_events": _roll_events_payload(cycle),
        "avg_days_in_trade": metrics.avg_days_in_trade,
        "avg_collateral": _money(metrics.avg_collateral),
        "roi_on_avg_wheel_pct": metrics.roi_on_avg_wheel_pct,
        "annualized_wheel_roc_pct": metrics.annualized_wheel_roc_pct,
        # Weekly PPD track for this one wheel. Empty for a non-wheel cycle --
        # profit_per_day is withheld there, so a running PPD makes no sense.
        "ppd_series": (
            # A closed wheel's PPD stops at its own end date, as profit_per_day does.
            weekly_ppd_series(
                realized_pl_series([cycle]),
                wheel_open_intervals([cycle], cycle.end_date or through),
                cycle.end_date or through,
            )
            if cycle.is_wheel
            else []
        ),
        "attribution_note": attribution_note,
        "transactions": rows,
    }


# --------------------------------------------------------------------------
# Directional (LC/LP) Trade Log card -- every long call/long put leg a
# cycle has, bought as a synthetic-stock bet or a protective hedge. Shown
# alongside the wheel card whenever a cycle has at least one long leg, not
# only for a lone ``kind == "directional"`` cycle -- an ordinary covered-
# call wheel that also bought a protective put gets both cards: its own
# wheel card unchanged, plus this one for the put (see
# _build_directional_card). Reuses the same OptionLeg economics every
# wheel card already relies on (fees already netted into every cash figure,
# see wheel.parser.Transaction.amount); the only genuinely new inputs are the
# live option-chain quote (implied volatility) and the Black-Scholes Greeks
# derived from it in wheel.optionsmath. Every leg is reported on its own --
# strike, expiration, cost, breakeven -- in the per-leg rows; DTE and
# strike/expiration are never blended across legs. The whole position's own
# breakeven (_position_breakeven below) is the exception: it is a genuine,
# exact figure -- not an approximation -- whenever every open leg shares the
# same option type and expiration (the common case: one contract bought
# across several fills, or several strikes of the same type), and is
# withheld (None) only when legs mix calls and puts or carry different
# expirations, where no single "at expiration" price is well-defined.
# --------------------------------------------------------------------------


def _call_payoff_breakeven(strike_weights: Sequence[tuple[float, float]], total_cost: float) -> float | None:
    """Stock price ``S`` where ``sum(weight * max(S - strike, 0)) ==
    total_cost`` -- the combined payoff of one or more long calls (or, via
    :func:`_position_breakeven`'s sign flip, long puts) nets to exactly
    zero. ``strike_weights`` is ``(strike, shares)`` pairs, ``shares > 0``
    (duplicate strikes are summed together first).

    The combined payoff is piecewise-linear in ``S``: flat at ``-total_cost``
    up to the lowest strike, then its slope increases by that strike's
    ``shares`` every time ``S`` crosses a strike. That makes it convex and
    non-decreasing, so (given at least one strike with positive weight and
    ``total_cost`` is what was actually paid, hence > 0) it crosses zero
    exactly once -- found here by walking the strikes left to right and
    linearly interpolating within the segment where the sign flips.
    """
    groups: dict[float, float] = {}
    for strike, weight in strike_weights:
        groups[strike] = groups.get(strike, 0.0) + weight
    if not groups:
        return None

    strikes = sorted(groups)
    value = -total_cost  # the payoff for any S at or below the lowest strike
    slope = 0.0
    for index, strike in enumerate(strikes):
        slope += groups[strike]  # this strike's shares are ITM for every S >= strike
        next_strike = strikes[index + 1] if index + 1 < len(strikes) else None
        if next_strike is None:
            return strike + (-value) / slope if slope > 1e-9 else None
        next_value = value + slope * (next_strike - strike)
        if value <= 1e-9 and next_value >= -1e-9 and slope > 1e-9:
            return strike + (-value) / slope
        value = next_value
    return None


def _position_breakeven(open_legs: Sequence[dict[str, Any]], total_cost_basis_open: float) -> float | None:
    """The whole position's own breakeven at expiration, or ``None`` when
    that isn't a single well-defined price (mixed calls and puts, or
    legs expiring on different dates -- see the per-leg ``breakeven_price``
    on each row instead). ``open_legs`` are the already-built per-leg
    dicts from :func:`_directional_leg_row`.
    """
    if not open_legs:
        return None
    rights = {leg["right"] for leg in open_legs}
    expirations = {leg["expiration"] for leg in open_legs}
    if len(rights) != 1 or len(expirations) != 1:
        return None
    right = next(iter(rights))
    pairs = [(leg["strike"], leg["contracts_open"] * OPTION_MULTIPLIER) for leg in open_legs]
    if right == "P":
        # intrinsic_put(S, K) == intrinsic_call(-S, -K): solve the mirrored
        # call problem on the negated strikes, then negate the root back.
        pairs = [(-strike, weight) for strike, weight in pairs]
    root = _call_payoff_breakeven(pairs, total_cost_basis_open)
    if root is None:
        return None
    return -root if right == "P" else root


def _directional_leg_row(
    leg: OptionLeg,
    *,
    through: date,
    today: date,
    current_price: float | None,
    option_mark_prices: dict[str, float],
    chain_quotes: dict[tuple[str, date, float, str], marketdata.OptionContractQuote],
) -> dict[str, Any]:
    """One long leg of a directional cycle. ``cost_basis_open``/
    ``capital_committed``/``max_loss_remaining`` all equal the same number
    for a standalone long option (what's still paid in on the open portion)
    -- they are reported as separate fields because they answer different
    questions on the card (cost basis, capital tied up, worst case), not
    because they are computed differently.
    """
    is_put = leg.right == "P"
    type_code = "LP" if is_put else "LC"
    is_open = leg.is_open
    contracts_open = leg.remaining_contracts

    cost_per_contract = abs(leg.cash_per_contract)  # already fee-net, see Transaction.amount
    cost_per_share = cost_per_contract / OPTION_MULTIPLIER
    cost_basis_open = cost_per_contract * contracts_open  # == abs(leg.open_premium)
    cost_basis_total = abs(leg.open_cash)  # the whole leg's original cost, closed contracts included

    mark_price = option_mark_prices.get(leg.occ_symbol) if is_open else None
    market_value = mark_price * OPTION_MULTIPLIER * contracts_open if mark_price is not None else None
    is_marked = market_value is not None
    # Conservative fallback for an open leg with no live mark (expires
    # worthless) -- the same convention cycle_metrics.option_open_pl already
    # uses for the wheel card; None (not 0) once the leg is fully closed,
    # since there is nothing left open to mark.
    unrealized_pl = (
        leg.unrealized_pl(mark_price) if is_marked else (leg.open_premium if is_open else None)
    )
    realized_pl = leg.realized_pl  # closed portion only; 0.0 until anything closes
    total_pl = realized_pl + (unrealized_pl or 0.0)

    breakeven = (leg.strike - cost_per_share) if is_put else (leg.strike + cost_per_share)
    distance_to_breakeven = current_price - breakeven if current_price is not None else None
    distance_to_breakeven_pct = (
        100.0 * distance_to_breakeven / current_price
        if distance_to_breakeven is not None and current_price
        else None
    )

    intrinsic_total = extrinsic_value = extrinsic_value_pct = None
    if current_price is not None:
        intrinsic_total = (
            intrinsic_value_per_share(spot=current_price, strike=leg.strike, right=leg.right)
            * OPTION_MULTIPLIER
            * contracts_open
        )
        if market_value is not None:
            extrinsic_value = market_value - intrinsic_total
            extrinsic_value_pct = 100.0 * extrinsic_value / market_value if market_value > 1e-9 else None

    days_to_expiry = (leg.expiry - today).days
    quote = chain_quotes.get((leg.underlying, leg.expiry, leg.strike, leg.right)) if is_open else None
    implied_volatility = quote.implied_volatility if quote else None
    # Liquidity read for the roll/exit checklist -- the same chain quote
    # already fetched for implied volatility, just two more of its fields.
    bid = quote.bid if quote else None
    ask = quote.ask if quote else None
    bid_ask_spread_pct = (
        100.0 * (ask - bid) / ask if bid is not None and ask is not None and ask > 1e-9 else None
    )

    greeks = None
    greeks_unavailable_reason = None
    if not is_open:
        greeks_unavailable_reason = "position is closed"
    elif days_to_expiry <= 0:
        greeks_unavailable_reason = "contract has expired"
    elif current_price is None:
        greeks_unavailable_reason = "no current stock price"
    elif implied_volatility is None:
        greeks_unavailable_reason = "implied volatility unavailable"
    else:
        greeks = black_scholes_greeks(
            spot=current_price,
            strike=leg.strike,
            days_to_expiry=days_to_expiry,
            implied_volatility=implied_volatility,
            right=leg.right,
            risk_free_rate=DIRECTIONAL_RISK_FREE_RATE_ASSUMPTION,
        )
        if greeks is None:
            greeks_unavailable_reason = "model inputs out of range"

    delta = greeks.delta if greeks else None
    delta_adjusted_shares = delta * OPTION_MULTIPLIER * contracts_open if delta is not None else None
    delta_adjusted_dollars = (
        delta_adjusted_shares * current_price
        if delta_adjusted_shares is not None and current_price is not None
        else None
    )

    capital_committed = leg.collateral_on(through)  # == cost_basis_open for a long leg

    return {
        "leg_id": leg.leg_id,
        "type_code": type_code,
        "right": leg.right,
        "strike": leg.strike,
        "expiration": _iso(leg.expiry),
        "days_to_expiry": days_to_expiry,
        "open_date": _iso(leg.open_date),
        "close_date": _iso(leg.close_date),
        "days_held": leg.days_held if not is_open else (today - leg.open_date).days,
        "is_open": is_open,
        "outcome": leg.outcome,
        "contracts_opened": round(leg.contracts, 4),
        "contracts_open": round(contracts_open, 4),
        "contracts_closed": round(leg.closed_contracts, 4),
        "cost_per_contract": _money(cost_per_contract),
        "cost_per_share": _money(cost_per_share),
        "cost_basis_open": _money(cost_basis_open),
        "cost_basis_total": _money(cost_basis_total),
        "market_value": _money(market_value),
        "market_value_is_live_mark": is_marked,
        "unrealized_pl": _money(unrealized_pl),
        "unrealized_pl_pct": (
            round(100.0 * unrealized_pl / cost_basis_open, 2)
            if unrealized_pl is not None and cost_basis_open > 1e-9
            else None
        ),
        "realized_pl": _money(realized_pl),
        "total_pl": _money(total_pl),
        "breakeven_price": _money(breakeven),
        "distance_to_breakeven": _money(distance_to_breakeven),
        "distance_to_breakeven_pct": (
            round(distance_to_breakeven_pct, 2) if distance_to_breakeven_pct is not None else None
        ),
        "intrinsic_value": _money(intrinsic_total) if intrinsic_total is not None else None,
        "extrinsic_value": _money(extrinsic_value),
        "extrinsic_value_pct": round(extrinsic_value_pct, 1) if extrinsic_value_pct is not None else None,
        "implied_volatility_pct": (
            round(implied_volatility * 100.0, 1) if implied_volatility is not None else None
        ),
        "quote_last_trade": _iso_dt(quote.last_trade_date) if quote else None,
        "bid": _money(bid),
        "ask": _money(ask),
        "bid_ask_spread_pct": round(bid_ask_spread_pct, 1) if bid_ask_spread_pct is not None else None,
        "delta": round(delta, 4) if delta is not None else None,
        "delta_adjusted_shares": round(delta_adjusted_shares, 2) if delta_adjusted_shares is not None else None,
        "delta_adjusted_dollars": _money(delta_adjusted_dollars),
        "delta_pct_of_100_shares": round(delta * 100.0, 1) if delta is not None else None,
        "gamma": round(greeks.gamma, 5) if greeks else None,
        "theta_per_day": _money(greeks.theta * OPTION_MULTIPLIER * contracts_open) if greeks else None,
        "vega": _money(greeks.vega * OPTION_MULTIPLIER * contracts_open) if greeks else None,
        "greeks_unavailable_reason": greeks_unavailable_reason,
        "capital_committed": _money(capital_committed),
        "max_loss_remaining": _money(cost_basis_open),
    }


def _build_directional_card(
    cycle: Cycle,
    through: date,
    *,
    today: date | None = None,
    current_price: float | None,
    option_mark_prices: dict[str, float],
    chain_quotes: dict[tuple[str, date, float, str], marketdata.OptionContractQuote],
    account_total_value: float | None,
) -> dict[str, Any] | None:
    """The directional (LC/LP) Trade Log card payload for every *long* leg
    this cycle has -- ``None`` only when it has none at all. This used to
    gate on ``cycle.kind == "directional"`` (a lone bought-options cycle
    with no CSP/covered-call ever sold), which hid the card for an
    otherwise-ordinary wheel that also carries a long hedge leg (e.g. a
    protective put bought alongside covered calls, still ``kind ==
    "wheel"`` because of those calls). The card now attaches whenever the
    cycle has at least one long leg, period -- short legs are filtered out
    here (never fed to :func:`_directional_leg_row`, whose cost/breakeven/
    max-loss formulas assume a bought, not sold, option) and stay the
    wheel card's own concern entirely; the two cards can both be shown for
    the same cycle. Per-leg detail from :func:`_directional_leg_row`, plus
    a position-level total that sums only the figures that are safe to sum
    across legs at different strikes or expirations (cost, market value,
    P&L, delta exposure, capital committed) -- never a single breakeven/
    DTE/strike blended across unlike contracts.
    """
    long_legs = [leg for leg in cycle.legs if leg.side == LONG]
    if not long_legs:
        return None

    legs = [
        _directional_leg_row(
            leg,
            through=through,
            today=today or through,
            current_price=current_price,
            option_mark_prices=option_mark_prices,
            chain_quotes=chain_quotes,
        )
        for leg in sorted(long_legs, key=lambda leg: (leg.open_date, leg.leg_id))
    ]
    open_legs = [row for row in legs if row["is_open"]]

    distinct_codes = {row["type_code"] for row in open_legs} or {row["type_code"] for row in legs}
    position_type = next(iter(distinct_codes)) if len(distinct_codes) == 1 else "MULTI"

    def _sum(field: str, rows: Sequence[dict[str, Any]] = legs) -> float:
        return sum(row[field] for row in rows if row.get(field) is not None)

    total_cost_basis_open = _sum("cost_basis_open", open_legs)
    total_market_value = (
        _sum("market_value", open_legs) if any(r["market_value"] is not None for r in open_legs) else None
    )
    any_unmarked_open_leg = any(r["is_open"] and not r["market_value_is_live_mark"] for r in open_legs)
    total_unrealized_pl = (
        _sum("unrealized_pl", open_legs) if any(r["unrealized_pl"] is not None for r in open_legs) else None
    )
    total_realized_pl = _sum("realized_pl")
    total_pl = total_realized_pl + (total_unrealized_pl or 0.0)
    # Everything ever paid across every leg, open or closed -- the base for
    # a closed position's return on cost (total P&L ÷ total paid), since a
    # closed position has no open cost basis left to divide by.
    total_cost_basis_all = _sum("cost_basis_total")
    first_open_date = min((row["open_date"] for row in legs if row["open_date"]), default=None)
    last_close_date = (
        max((row["close_date"] for row in legs if row["close_date"]), default=None) if not open_legs else None
    )

    # Summed only over legs whose delta is actually known -- a leg with no
    # usable quote/IV contributes nothing, never a guessed value. That makes
    # the net figure an understatement whenever it's not every open leg, so
    # `net_delta_known_for_all_open_legs` says whether it is the *whole*
    # position's exposure or only part of it; the card must show that
    # caveat rather than present a partial sum as the complete answer.
    any_delta_known = any(r["delta_adjusted_shares"] is not None for r in open_legs)
    net_delta_known_for_all_open_legs = bool(open_legs) and all(
        r["delta_adjusted_shares"] is not None for r in open_legs
    )
    net_delta_adjusted_shares = _sum("delta_adjusted_shares", open_legs) if any_delta_known else None
    net_delta_adjusted_dollars = (
        _sum("delta_adjusted_dollars", open_legs)
        if any(r["delta_adjusted_dollars"] is not None for r in open_legs)
        else None
    )
    capital_committed = _sum("capital_committed", open_legs)
    max_loss_remaining = _sum("max_loss_remaining", open_legs)
    capital_committed_pct_of_account = (
        round(100.0 * capital_committed / account_total_value, 2)
        if account_total_value and capital_committed
        else None
    )
    # Magnitude only -- a put's delta-adjusted $ is negative (downside
    # exposure), but this ratio answers "how much stock-like movement per
    # dollar paid in," which is a size question, not a direction one; the
    # signed cells above already carry the bullish/bearish distinction.
    # Computed from the unrounded sums above, never from the `_money()`-
    # rounded dict values, so it always reconciles exactly with
    # net_delta_adjusted_dollars / capital_committed at full precision.
    exposure_to_capital_ratio = (
        round(abs(net_delta_adjusted_dollars) / capital_committed, 4)
        if net_delta_adjusted_dollars is not None and capital_committed > 1e-9
        else None
    )

    position_breakeven = _position_breakeven(open_legs, total_cost_basis_open)
    position_breakeven_distance = (
        current_price - position_breakeven if position_breakeven is not None and current_price is not None else None
    )
    position_breakeven_distance_pct = (
        100.0 * position_breakeven_distance / current_price
        if position_breakeven_distance is not None and current_price
        else None
    )

    return {
        "position_type": position_type,
        "status": "OPEN" if open_legs else "CLOSED",
        "legs": legs,
        "open_leg_count": len(open_legs),
        "total_leg_count": len(legs),
        "current_price": _money(current_price),
        "total_cost_basis_open": _money(total_cost_basis_open),
        "total_market_value": _money(total_market_value),
        "market_value_is_live_mark": bool(open_legs) and not any_unmarked_open_leg,
        "total_unrealized_pl": _money(total_unrealized_pl),
        "total_unrealized_pl_pct": (
            round(100.0 * total_unrealized_pl / total_cost_basis_open, 2)
            if total_unrealized_pl is not None and total_cost_basis_open > 1e-9
            else None
        ),
        "total_realized_pl": _money(total_realized_pl),
        "total_pl": _money(total_pl),
        "total_cost_basis_all": _money(total_cost_basis_all),
        "total_return_on_cost_pct": (
            round(100.0 * total_pl / total_cost_basis_all, 2) if total_cost_basis_all > 1e-9 else None
        ),
        "first_open_date": first_open_date,
        "last_close_date": last_close_date,
        "net_delta_adjusted_shares": (
            round(net_delta_adjusted_shares, 2) if net_delta_adjusted_shares is not None else None
        ),
        "net_delta_adjusted_dollars": _money(net_delta_adjusted_dollars),
        "net_delta_known_for_all_open_legs": net_delta_known_for_all_open_legs,
        "capital_committed": _money(capital_committed),
        "max_loss_remaining": _money(max_loss_remaining),
        "capital_committed_pct_of_account": capital_committed_pct_of_account,
        "exposure_to_capital_ratio": exposure_to_capital_ratio,
        "position_breakeven": _money(position_breakeven),
        "position_breakeven_distance": _money(position_breakeven_distance),
        "position_breakeven_distance_pct": (
            round(position_breakeven_distance_pct, 2) if position_breakeven_distance_pct is not None else None
        ),
    }


def _hedge_pl_phrase(value: float | None) -> str:
    if value is None:
        return "at an unknown value, because there is no current share price"
    if value > 1:
        return f"up +${value:,.0f}"
    if value < -1:
        return f"down ${abs(value):,.0f}"
    return "roughly even"


def _merge_same_contract_legs(legs: Sequence[OptionLeg]) -> OptionLeg:
    """Fold multiple open long legs for the very same contract (same right,
    strike and expiry) into one -- a hedge built up over separate buys, or
    one order that filled in pieces, is a single position to a viewer, not
    several identical-looking hedge cards. Mirrors ``_merge_same_contract_rows``,
    the open-positions-table equivalent, but at the leg level so the merged
    leg's own properties (``remaining_contracts``, ``cash_per_contract``, ...)
    stay correct for ``_open_hedge_entry`` to read -- including the rare case
    where one of the fills has since been partially closed.
    """
    if len(legs) == 1:
        return legs[0]
    base = legs[0]
    return replace(
        base,
        leg_id="+".join(leg.leg_id for leg in legs),
        contracts=sum(leg.contracts for leg in legs),
        open_date=min(leg.open_date for leg in legs),
        open_cash=sum(leg.open_cash for leg in legs),
        open_fees=sum(leg.open_fees for leg in legs),
        closes=[close for leg in legs for close in leg.closes],
    )


def _open_hedge_entry(
    cycle: Cycle,
    leg,
    through: date,
    *,
    today: date | None = None,
    name: str | None,
    current_price: float | None,
    dividends: float,
    metrics_cache: dict[tuple[str, date, float | None, float], Any] | None = None,
) -> dict[str, Any]:
    """One open, unpaired long option leg -- a protective put/call still on the
    books -- with the timing and position figures the banner needs to say "keep
    writing premium against it" vs "wind it down."

    The decision is driven by ``days_to_expiry`` (the phase) and by where the
    whole wheel actually stands: ``wheel_pl_now`` is the cycle's mark-to-market
    P&L -- realized option + realized stock + dividends + open-option value at
    expiry + unrealized stock. ``premium_written_since`` (net realized P&L of
    every CSP/covered-call leg in the cycle that *closed* on or after this hedge
    opened) is reported as a plain fact, not as "the hedge is paid for": that
    premium may have turned into shares now underwater. There is no options
    quote feed here, so the hedge's own market value can't be shown -- only its
    ``intrinsic_now`` floor.

    A hedge whose ``intrinsic_now`` already covers most of what it cost (see
    ``HEDGE_DEEP_ITM_COST_FRACTION``) reports as DIRECTIONAL regardless of
    ``cycle.is_wheel``: once intrinsic value dominates, "runway left to sell
    puts against it" / "sell it to salvage its time value" is no longer true,
    it's carrying a same-size directional bet on top of the wheel. This
    doesn't apply once the leg is actually EXPIRING -- time pressure is the
    more useful thing to surface there regardless of moneyness.
    """
    today = today or through
    days_to_expiry = (leg.expiry - today).days
    days_open = max((today - leg.open_date).days, 0)
    cost = abs(leg.open_cash)  # debit paid, as a positive number
    contracts = leg.remaining_contracts
    is_put = leg.right == "P"
    kind = "put" if is_put else "call"

    if days_to_expiry <= HEDGE_EXPIRING_DAYS:
        phase = "expiring"
    elif days_to_expiry <= HEDGE_WIND_DOWN_DAYS:
        phase = "wind_down"
    else:
        phase = "runway"

    intrinsic = None
    if current_price is not None and leg.strike is not None:
        per_share = max(0.0, leg.strike - current_price) if is_put else max(0.0, current_price - leg.strike)
        intrinsic = per_share * OPTION_MULTIPLIER * contracts

    # This trade's own P&L, isolated from the rest of the cycle: what it's
    # worth today (intrinsic -- no quote feed, so this is a floor, the real
    # mark is intrinsic or better) minus what it cost. Real P&L is >= this,
    # never worse -- any remaining time value only helps it. Distinct from
    # wheel_pl_now below, which blends in the whole cycle's premium history
    # and share P&L -- the right "are we winning" number for a genuine
    # protective hedge, but not an answer to "is this trade itself up or
    # down," which is what DIRECTIONAL is about.
    trade_pl_floor = (intrinsic - cost) if intrinsic is not None else None

    # A wheel-attached hedge that's gone deep ITM reads as DIRECTIONAL too --
    # see HEDGE_DEEP_ITM_COST_FRACTION. Not once it's actually EXPIRING
    # though: "close it or let it lapse" already holds there regardless of
    # moneyness, and the time pressure is the more useful thing to surface.
    deep_itm = (
        phase != "expiring"
        and intrinsic is not None
        and cost > 0
        and intrinsic >= HEDGE_DEEP_ITM_COST_FRACTION * cost
    )

    metrics = _cached_cycle_metrics(metrics_cache, cycle, through, current_price=current_price, dividends=dividends)
    shares_held = sum(lot.remaining for lot in cycle.share_lots if lot.remaining > 1e-9)
    non_stock_pl = (
        metrics.option_realized_pl + metrics.stock_realized_pl + dividends + metrics.option_open_premium
    )
    stock_unrealized = metrics.stock_unrealized_pl
    wheel_pl_now = (
        None
        if shares_held > 1e-9 and stock_unrealized is None
        else non_stock_pl + (stock_unrealized or 0.0)
    )

    premium_written_since = None
    if cycle.is_wheel:
        premium_written_since = sum(
            other.realized_pl
            for other in cycle.legs
            if other.strategy in (CSP, COVERED_CALL)
            and other.close_date is not None
            and other.close_date >= leg.open_date
        )

    label = f"long ${leg.strike:g} {kind}"
    pl_phrase = _hedge_pl_phrase(wheel_pl_now)
    losing = wheel_pl_now is not None and wheel_pl_now < -1
    intrinsic_phrase = f" (${intrinsic:,.0f} today)" if intrinsic is not None else ""

    if not cycle.is_wheel or deep_itm:
        headline = f"DIRECTIONAL · {days_to_expiry}d"
        if not cycle.is_wheel:
            if phase == "runway":
                message = (
                    f"A {kind} bought outright as a bet on the share price, with no cash from "
                    f"sold options paying for it. It loses a little value every day simply "
                    f"because time is passing. Sell it, or keep the bet on purpose."
                )
            else:
                message = (
                    f"A {kind} bought outright as a bet on the share price, {days_to_expiry} "
                    f"days left. Sell it while part of its price still pays for the time "
                    f"remaining, or hold it for the move; no sold options cover its cost."
                )
        else:
            # Wheel-attached, but intrinsic value now dwarfs the original
            # premium -- it's carrying a directional bet the size of the
            # hedge itself, not cheap insurance with runway left to sell
            # puts against.
            message = (
                f"This protective {kind} cost ${cost:,.0f}, and ${intrinsic:,.0f} of its value "
                f"is now just the gap between its strike and the share price, not payment for "
                f"the time it has left. It behaves like a bet on the share price rather than "
                f"insurance. Sell it to bank the move, or keep it on purpose for more."
            )
        phase = "directional"
    elif phase == "runway":
        headline = f"RUNWAY · {days_to_expiry}d"
        if losing:
            message = (
                f"This position is {pl_phrase}"
                f"{' with shares worth less than they cost' if shares_held > 1e-9 else ''}. "
                f"Keep this protective {kind} and keep selling options to pay for it. Do not "
                f"close it while the position is behind."
            )
        else:
            message = (
                f"{days_to_expiry} days left on this protective {kind}, enough time to keep "
                f"selling options while it covers you. Plan to sell it with about two months "
                f"left, while part of its price still pays for the time remaining."
            )
    elif phase == "wind_down":
        headline = f"WIND DOWN · {days_to_expiry}d"
        message = (
            f"{days_to_expiry} days left, under two months. Sell this protective {kind} now "
            f"while part of its price still pays for the time remaining{intrinsic_phrase}, "
            f"then stop selling new options against it."
        )
        if losing:
            message += (
                f" This position is {pl_phrase}; replace it with one expiring later if you "
                f"still want the cover."
            )
    else:  # expiring
        headline = f"EXPIRING · {days_to_expiry}d"
        message = (
            f"{days_to_expiry} days left, so almost none of its price still pays for time "
            f"remaining{intrinsic_phrase}. Sell it, or let it expire."
        )

    return {
        "cycle_id": cycle.cycle_id,
        "underlying": cycle.underlying,
        "name": name,
        "is_wheel": cycle.is_wheel,
        "right": leg.right,
        "strike": leg.strike,
        "label": label,
        "expiry": _iso(leg.expiry),
        "opened": _iso(leg.open_date),
        "contracts": contracts,
        "shares_held": round(shares_held, 4),
        "days_open": days_open,
        "days_to_expiry": days_to_expiry,
        "cost": _money(cost),
        "wheel_pl_now": _money(wheel_pl_now),
        "premium_written_since": _money(premium_written_since),
        "current_price": _money(current_price),
        "intrinsic_now": _money(intrinsic),
        "trade_pl_floor": _money(trade_pl_floor),
        "phase": phase,
        "headline": headline,
        "message": message,
    }


def _recent_assigned_closes(
    cycles: Sequence[Cycle],
    since: date,
    names: dict[str, str],
) -> list[dict[str, Any]]:
    """Wheel legs that were assigned (a put -> shares bought, a call -> shares
    called away) and finished closing on or after ``since`` (the calendar passes
    ~6 months back) -- flattened for the expiration calendar's faded "what just
    happened" bars. ``capital`` is the strike notional that changed hands
    (``strike x 100 x contracts``), so an assigned covered call reads the same
    size whether or not its shares were tracked in this export.
    """
    out: list[dict[str, Any]] = []
    for cycle in cycles:
        for leg in cycle.legs:
            if leg.is_open or leg.outcome != "ASSIGNED":
                continue
            if leg.strategy not in (CSP, COVERED_CALL):
                continue
            close_date = leg.close_date
            if close_date is None or close_date < since:
                continue
            strike = leg.strike or 0.0
            contracts = leg.contracts or 0.0
            out.append(
                {
                    "underlying": cycle.underlying,
                    "name": names.get(cycle.underlying),
                    "cycle_id": cycle.cycle_id,
                    "type": "CSP" if leg.strategy == CSP else "CC",
                    "strike": leg.strike,
                    "contracts": round(contracts, 4),
                    "close_date": _iso(close_date),
                    "outcome": "ASSIGNED",
                    "capital": round(strike * OPTION_MULTIPLIER * contracts, 2),
                    "realized_pl": _money(leg.realized_pl),
                }
            )
    out.sort(key=lambda r: (r["close_date"], r["underlying"]))
    return out


def _open_position_row(
    cycle: Cycle,
    leg,
    through: date,
    *,
    today: date | None = None,
    name: str | None,
    last_close: float | None,
    prev_close: float | None,
    cost_basis: float | None,
    wheel_breakeven: float | None,
    wheel_phase: str | None = None,
    profit_target_fields: dict[str, Any] | None = None,
    cc_exit_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One open option leg -- a short covered call / cash-secured put, or a long
    put / call (a protective hedge or a directional punt) -- framed the way the
    Open option positions table wants it. Raw numbers only; the frontend formats
    and colors.

    ``net_premium`` is the cash still standing on the un-closed portion: a credit
    (positive) for a short leg, a debit (negative) for a long one -- the sign is
    the table's "premium paid" cue, reinforced by the row background.

    ``breakeven`` is per position. Short put: ``strike - premium/share``. Short
    call: the backing shares' break-even (``cost_basis - premium/share``), or
    ``None`` when the pre-history shares carry no known basis. Long put:
    ``strike - cost/share``; long call: ``strike + cost/share`` -- the buyer's
    at-expiry break-even. ``wheel_breakeven`` is the whole cycle's campaign
    break-even price (the Trade Log's "Break-even price"), passed in from the
    already-built Trade Log and ``None`` for a cycle holding no shares yet.

    Despite the field name, ``last_close`` is the *live* last-trade price when
    Dashboard._current_prices() had one (falling back to the latest completed
    session's close otherwise) -- kept as ``last_close`` throughout this
    module and the JSON payload for API stability, not because it's still
    literally a close.

    ``moneyness_pct`` is signed so positive means the strike is out-of-the-money
    and negative means in-the-money, measured against ``last_close`` -- a raw
    geometric reading, side-agnostic; the frontend decides which sign is
    "favorable" per side. ``annualized_yield_pct`` scales the net credit over
    ``strike x 100 x contracts`` to a year over the contract's open->expiry span,
    and is ``None`` for a long leg (premium paid is a cost, not a yield on
    committed collateral).
    """
    contracts = leg.remaining_contracts
    is_put = leg.right == "P"
    is_long = leg.side == LONG
    # Cash still standing on the un-closed portion (fees already netted into every
    # cash figure the parser produces): a credit for a short leg, a debit (so a
    # negative number here) for a long one.
    net_premium = leg.open_premium
    shares = contracts * OPTION_MULTIPLIER
    premium_per_share = net_premium / shares if shares else None

    if is_long:
        cost_per_share = abs(premium_per_share or 0.0)
        breakeven = (leg.strike - cost_per_share) if is_put else (leg.strike + cost_per_share)
    elif is_put:
        breakeven = leg.strike - (premium_per_share or 0.0)
    elif cost_basis is not None:
        breakeven = cost_basis - (premium_per_share or 0.0)
    else:
        breakeven = None

    moneyness_pct = None
    in_the_money = None
    if last_close:
        cushion = (last_close - leg.strike) if is_put else (leg.strike - last_close)
        moneyness_pct = 100.0 * cushion / last_close
        in_the_money = moneyness_pct < 0

    last_close_pct = (
        100.0 * (last_close - prev_close) / prev_close
        if last_close is not None and prev_close
        else None
    )

    contract_days = (leg.expiry - leg.open_date).days
    denom = leg.strike * OPTION_MULTIPLIER * contracts
    annualized_yield_pct = (
        None
        if is_long or not denom or contract_days <= 0
        else 100.0 * (net_premium / denom) * (365.0 / contract_days)
    )

    if is_long:
        type_ = "LP" if is_put else "LC"
    else:
        type_ = "CSP" if is_put else "CC"

    # "Min. Profit Captured" -- an intrinsic-only estimate of how much of the
    # credit is banked. Intrinsic value is the *smallest* a buy-to-close could
    # cost (time value only ever adds to it), so this is an OPTIMISTIC upper
    # estimate: the real captured %, once time value is paid to close, is lower.
    # An out-of-the-money short reads 100 -- "no intrinsic left to buy back",
    # not "fully realized". None for longs, or with no last close / no credit.
    min_profit_captured_pct = None
    est_close_cost = None
    if not is_long and last_close and net_premium and net_premium > 0:
        intrinsic_per_share = (
            max(leg.strike - last_close, 0.0) if is_put else max(last_close - leg.strike, 0.0)
        )
        est_close_cost = intrinsic_per_share * shares
        min_profit_captured_pct = min(100.0, 100.0 * (net_premium - est_close_cost) / net_premium)

    return {
        "cycle_id": cycle.cycle_id,
        "underlying": cycle.underlying,
        "name": name,
        "type": type_,
        "side": "LONG" if is_long else "SHORT",
        "right": leg.right,
        "strike": leg.strike,
        "expiration": _iso(leg.expiry),
        "days_to_expiry": (leg.expiry - (today or through)).days,
        "open_date": _iso(leg.open_date),
        "contracts": round(contracts, 4),
        # Signed like the Trade Log's signed_quantity: a long leg reads positive,
        # a short leg negative. Not color-coded on the frontend.
        "signed_contracts": round(contracts if is_long else -contracts, 4),
        "open_price": leg.open_price,
        "net_premium": _money(net_premium),
        "breakeven": _money(breakeven),
        "wheel_breakeven": _money(wheel_breakeven),
        "wheel_phase": wheel_phase,
        **(profit_target_fields or _profit_target_fields(None)),
        **(cc_exit_fields or _cc_exit_fields(None)),
        "moneyness_pct": round(moneyness_pct, 2) if moneyness_pct is not None else None,
        "in_the_money": in_the_money,
        "last_close": _money(last_close),
        "last_close_pct": round(last_close_pct, 2) if last_close_pct is not None else None,
        "annualized_yield_pct": (
            round(annualized_yield_pct, 2) if annualized_yield_pct is not None else None
        ),
        "collateral": None if is_long else _money(denom),
        "cost_basis": _money(cost_basis),
        "shares_tracked": leg.shares_tracked,
        "min_profit_captured_pct": (
            round(min_profit_captured_pct, 1) if min_profit_captured_pct is not None else None
        ),
        "est_close_cost": _money(est_close_cost),
    }


def _merge_same_contract_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fold multiple open-leg rows for the very same contract (same cycle,
    type, strike and expiration) into one -- a single order that filled in
    pieces (LNC: 3 contracts then 1 more, same strike, same expiry, same
    day) is one position to a viewer, not several identical-looking rows.
    The Trade Log ledger still lists every fill separately; only this
    summary table merges them.

    Every field but the handful below is identical across the group already
    (same cycle, same strike, same underlying market data), so it's copied
    from the first row untouched. The handful that scale with contract count
    are re-summed from scratch rather than picked from either row.
    """
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    order: list[tuple[Any, ...]] = []
    for row in rows:
        key = (row["cycle_id"], row["type"], row["strike"], row["expiration"])
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(row)

    merged: list[dict[str, Any]] = []
    for key in order:
        group = groups[key]
        if len(group) == 1:
            merged.append(group[0])
            continue
        base = dict(group[0])
        contracts = sum(r["contracts"] for r in group)
        signed_contracts = sum(r["signed_contracts"] for r in group)
        net_premium = sum(r["net_premium"] or 0.0 for r in group)
        collateral = (
            sum(r["collateral"] for r in group) if all(r["collateral"] is not None for r in group) else None
        )
        est_close_cost = (
            sum(r["est_close_cost"] for r in group)
            if all(r["est_close_cost"] is not None for r in group)
            else None
        )
        open_price = (
            sum((r["open_price"] or 0.0) * r["contracts"] for r in group) / contracts
            if contracts and all(r["open_price"] is not None for r in group)
            else None
        )
        # Annualized yield is per dollar of capital committed, so it combines
        # by weighting each fill's yield by its own collateral -- a plain
        # average would let a 1-contract fill distort a 3-contract one.
        annualized_yield_pct = None
        if all(r["annualized_yield_pct"] is not None for r in group):
            weight_total = sum(r["collateral"] or 0.0 for r in group)
            annualized_yield_pct = (
                round(sum((r["annualized_yield_pct"] or 0.0) * (r["collateral"] or 0.0) for r in group) / weight_total, 2)
                if weight_total
                else round(sum(r["annualized_yield_pct"] for r in group) / len(group), 2)
            )
        min_profit_captured_pct = (
            round(min(100.0, 100.0 * (net_premium - est_close_cost) / net_premium), 1)
            if est_close_cost is not None and net_premium
            else None
        )
        base.update(
            {
                "contracts": round(contracts, 4),
                "signed_contracts": round(signed_contracts, 4),
                "net_premium": _money(net_premium),
                "collateral": _money(collateral) if collateral is not None else None,
                "open_price": open_price,
                "open_date": min((r["open_date"] for r in group if r["open_date"]), default=base["open_date"]),
                "annualized_yield_pct": annualized_yield_pct,
                "est_close_cost": _money(est_close_cost) if est_close_cost is not None else None,
                "min_profit_captured_pct": min_profit_captured_pct,
            }
        )
        merged.append(base)
    return merged


def _btc_target(open_price: float, fraction: float) -> float:
    """One rung of the buy-to-close ladder: ``fraction`` of the original
    credit per share, rounded down to the nearest dime (a tenth of a
    dollar) once that clears ten cents a share -- below that a dime floor
    is too coarse relative to the price itself, so it falls back to the
    usual nearest-cent rounding instead. Rounding down, not to nearest: a
    limit order priced a fraction above the true target would sit there
    unfilled instead of erring toward closing early.
    """
    raw = open_price * fraction
    if raw <= 0.10:
        return _money(raw)
    # The tiny epsilon absorbs float noise (0.35 x 0.2 is really
    # 0.34999999999999997 in binary) that would otherwise floor a value
    # like $0.70 down to $0.60.
    return math.floor(raw * 10 + 1e-9) / 10


def _btc_targets(row: dict[str, Any]) -> list[float] | None:
    """The standing buy-to-close ladder for one open short CSP/CC leg --
    ``None`` for a long leg or a no-contract row, neither of which is
    something to buy back.

    Three fixed rungs, 50% / 20% / 10% of the credit collected, always
    shown together rather than the app picking one: 50% is the common
    cash-secured-put target, 20%/10% the covered-call ones (worth holding
    for early in its life, worth locking in once most of the time value is
    gone) -- but exactly where a given position sits is for the trader to
    judge, not this table. Reads off ``open_price`` -- the per-share credit
    already on the row -- so this needs no live option quote, only the
    trade's own history.
    """
    if row.get("type") not in ("CC", "CSP"):
        return None
    open_price = row.get("open_price")
    if open_price is None:
        return None
    return [_btc_target(open_price, f) for f in (0.5, 0.2, 0.1)]


# Target annualized return a rolled contract needs to clear for the roll
# itself to be worth doing, versus just taking the assignment/call-away. The
# same wheel minimum a new CSP has to clear (CSP TO ENTER), one constant.
_ROLL_TARGET_ANNUALIZED_YIELD = cspentry.MIN_ANNUALIZED_RETURN_PCT / 100


def _next_week_friday(today: date) -> date:
    """The Friday of the week *after* this one -- the floor for the roll-to
    expiry this app assumes when sizing a minimum roll credit. Skips the
    nearer Friday (today's own week) since a position already this close to
    a decision is rarely rolled into an expiry just days out. Only a floor:
    a contract already dated further out than this gets priced against its
    own expiry instead (see the caller in ``_build_open_positions``) --
    rolling means pushing the date out, never pulling it in.
    """
    this_friday = today + timedelta(days=(4 - today.weekday()) % 7)
    return this_friday + timedelta(days=7)


def _roll_target_date(
    ticker: str,
    today: date,
    own_expiry: date | None,
    expirations_by_ticker: dict[str, list[date]],
) -> date | None:
    """The date a roll should be priced against for ``ticker``: the earliest
    expiration that is both a real possibility for this ticker and strictly
    *later* than the contract's own current expiry -- a roll can't land on
    or before the contract it's replacing, only push the date out.

    A ticker confirmed monthly-only (see ``marketdata.has_weekly_options``)
    uses its own next real listed date past ``own_expiry`` -- JXN's current
    contract expiring Oct 16 rolls to Nov 20, its actual next expiration, not
    "next week's Friday," which usually isn't a real contract for a
    monthly-only name at all. A weekly-enabled ticker (or one with too little
    fetched data to tell, the more common case) uses next week's Friday from
    both today and from the contract's own expiry, whichever is later --
    never sooner than a sensible planning horizon, never at or before the
    current contract.

    Returns ``None`` when this ticker has never once been fetched
    successfully (no cache entry at all -- ``ticker`` is simply absent from
    ``expirations_by_ticker``, not just present with an empty list): a fresh
    fetch failure with nothing to fall back on. Guessing "weekly" here would
    be silently wrong for a ticker that's actually monthly-only, so this
    reports unknown instead, the same as any other missing-data figure in
    this app shows as "--" rather than a fabricated number.
    """
    if ticker not in expirations_by_ticker:
        return None
    expirations = expirations_by_ticker[ticker]
    weekly = marketdata.has_weekly_options(expirations, today)
    # Never sooner than real today, even if the row's own expiry comes from
    # a stale export that's already in the past -- otherwise the monthly
    # branch below can hand back a "roll target" that's already gone by,
    # giving a negative DTE and a nonsensical Min Roll Premium.
    after = max(own_expiry, today) if own_expiry else today
    if weekly is False:
        later = [d for d in expirations if d > after]
        if later:
            return min(later)
        # No real date on file past the current contract (a short/stale
        # fetch) -- fall through to the weekly formula as a last resort.
    return _next_week_friday(after)


def _min_roll_premium(strike: float | None, dte: int) -> float | None:
    """The minimum per-share credit worth collecting to roll into a new
    contract ``dte`` days out, instead of just taking the assignment (CSP)
    or the call-away (CC): the credit that alone clears
    ``_ROLL_TARGET_ANNUALIZED_YIELD`` annualized on the position's strike
    over the ``dte`` stretch. Per share, like the Recommended BTC ladder
    and every other price on this row, not per contract -- multiply by 100
    x contracts for the total credit needed. Below this, the roll isn't
    being paid enough to beat letting the current contract resolve.
    """
    if strike is None:
        return None
    return _money(strike * (dte / 365) * _ROLL_TARGET_ANNUALIZED_YIELD)


def _no_contract_open_position_row(
    wheel: dict[str, Any],
    gap_pct: float | None,
    earnings_row: dict[str, Any] | None,
    today: date,
    prev_close: float | None,
) -> dict[str, Any]:
    """A position with no open option leg right now: shares held with
    nothing written against them (a wheel awaiting a call, a plain
    buy-and-hold lot, assigned shares never covered), or a wheel with a
    current phase but no leg at all (e.g. between cycles, ready for a fresh
    CSP entry). Shaped exactly like `_open_position_row`'s return so the
    merged Open option positions table needs no special-casing beyond the
    null checks it already makes for missing target fields. Wheel-level
    fields (cost basis, wheel breakeven, shares held) come straight off
    ``wheel``, the same Trade Log wheel dict `_build_open_positions` already
    draws its real leg rows' wheel-level fields from; ``gap_pct`` is the one
    figure only the Wheel price targets banner computes (so it's `None` for
    a position with no phase target), passed in rather than redone here.

    Two fields that look leg-specific are filled anyway because they aren't:
    ``last_close_pct`` is the ticker's own daily move, unrelated to any
    contract, computed the same way `_open_position_row` computes it. And
    while shares are held, ``breakeven`` is the raw cost basis --
    `_open_position_row`'s own CC formula, cost basis minus this leg's
    premium/share, with that premium at its natural zero since there is no
    leg. Every other leg-specific field (strike, expiration, moneyness,
    yield, collateral, quantity, premium, ...) has no such contract-free
    reading and stays `None`, read by the frontend as the "no current
    contract" dash.
    """
    earnings_date = (earnings_row or {}).get("earnings_date")
    current_price = wheel.get("current_price")
    last_close_pct = (
        100.0 * (current_price - prev_close) / prev_close
        if current_price is not None and prev_close
        else None
    )
    cost_basis = wheel.get("cost_basis_per_share")
    shares_held = wheel.get("shares_held") or 0.0
    breakeven = cost_basis if shares_held > 1e-9 and cost_basis is not None else None
    return {
        "cycle_id": wheel["cycle_id"],
        "underlying": wheel["underlying"],
        "name": wheel.get("name"),
        "type": None,
        "side": None,
        "right": None,
        "strike": None,
        "expiration": None,
        "days_to_expiry": None,
        "open_date": None,
        "contracts": None,
        "signed_contracts": None,
        "open_price": None,
        "net_premium": None,
        "breakeven": _money(breakeven),
        "wheel_breakeven": _money(wheel.get("wheel_breakeven_price")),
        "wheel_phase": wheel.get("wheel_phase"),
        **_profit_target_fields(wheel),
        **_cc_exit_fields(wheel),
        "moneyness_pct": None,
        "in_the_money": None,
        "last_close": _money(current_price),
        "last_close_pct": round(last_close_pct, 2) if last_close_pct is not None else None,
        "annualized_yield_pct": None,
        "collateral": None,
        "cost_basis": _money(cost_basis),
        "shares_tracked": None,
        "min_profit_captured_pct": None,
        "est_close_cost": None,
        "earnings_date": earnings_date,
        "days_to_earnings": (date.fromisoformat(earnings_date) - today).days if earnings_date else None,
        "gap_pct": gap_pct,
        "shares_held": wheel.get("shares_held"),
    }


def _reconciliation(
    transactions: Sequence[Transaction],
    cycles: Sequence[Cycle],
    reports: Sequence[ParseReport],
    unmatched_cash: float,
) -> dict[str, Any]:
    """Prove the model did not gain or lose a cent against the broker file.

    Summing every opening and closing cash figure the engine holds must equal the
    sum of the ``Amount ($)`` column, because the engine only ever redistributes
    those figures across lots -- it never derives cash from price x quantity.

    ``unmatched_cash`` is the one legitimate gap: a date filter can include a
    buy-back whose sell-to-open sits outside the window, leaving cash with no leg
    to attach to.  It is added back before the balance check so a filtered view
    does not look like a bookkeeping error.
    """
    # Only rows the engine actually consumes belong in the identity. Dividends,
    # collateral marks and other non-trade rows are real cash but are not part of
    # any option leg, so counting them would guarantee a false mismatch.
    option_rows = [t for t in transactions if t.is_option and t.action in OPTION_ACTIONS]
    equity_rows = [t for t in transactions if not t.is_option]
    other_rows = [t for t in transactions if t.is_option and t.action not in OPTION_ACTIONS]

    file_total = sum(transaction.amount for transaction in option_rows)
    model_total = sum(
        leg.open_cash + sum(close.cash for close in leg.closes)
        for cycle in cycles
        for leg in cycle.legs
    )
    # Equity cash is real broker cash but lives on share lots, not option legs, so
    # it is reported alongside rather than folded into the option-leg identity.
    equity_cash = sum(transaction.amount for transaction in equity_rows)
    synthetic = sum(
        assignment.cash for cycle in cycles for assignment in cycle.assignments if assignment.synthetic
    )
    delta = file_total - model_total - unmatched_cash
    return {
        "file_cash_total": _money(file_total),
        "model_cash_total": _money(model_total),
        "unmatched_cash": _money(unmatched_cash),
        "equity_cash_total": _money(equity_cash),
        "equity_rows": len(equity_rows),
        "non_trade_rows": len(other_rows),
        "delta": round(delta, 6),
        "balanced": abs(delta) < 0.005,
        "rows_checked": sum(report.reconciled for report in reports),
        "row_failures": [
            failure for report in reports for failure in report.reconcile_failures
        ],
        "reconcile_rate_pct": round(
            100.0
            * sum(report.reconciled for report in reports)
            / max(
                1,
                sum(report.reconciled + len(report.reconcile_failures) for report in reports),
            ),
            4,
        ),
        "synthetic_assignment_cash": _money(synthetic),
        "note": (
            "Cash from option trades is taken exactly as your broker reported it."
            + (
                f" {len(equity_rows)} share trades in the file supply the real share prices."
                if equity_rows
                else " Your file lists no share trades, so when an option was exercised the "
                "share purchase or sale is worked out at the option's strike price instead."
            )
        ),
    }


# --------------------------------------------------------------------------
# Dataset
# --------------------------------------------------------------------------

# How long Dashboard._current_prices() trusts its own in-memory live-quote
# fetch before re-fetching. Long enough that a burst of requests (Combined's
# six-plus per-account builds, a user clicking through filters) shares one
# fetch; short enough that a live price left open in a browser tab all
# session doesn't read stale minutes into the close. Matches the frontend's
# LIVE_PRICE_POLL_MS (wheel/static/app.js) so its periodic poll actually
# lands a fresh quote each time instead of re-reading this cache.
_LIVE_PRICE_TTL_SECONDS = 15.0

# Option-chain snapshots, shared by every Dashboard in the process (see
# Dashboard._option_chains): {(ticker, expiry): (monotonic fetch time,
# snapshot | None, warning | None, UTC fetch time)}. The lock guards the dict
# only; fetches run outside it, so two concurrent builds can at worst fetch
# the same stale pair twice.
_OPTION_CHAIN_CACHE: dict[tuple[str, date], tuple[float, Any, str | None, datetime]] = {}
_OPTION_CHAIN_CACHE_LOCK = threading.Lock()
# Every (ticker, expiry) a build has read from _OPTION_CHAIN_CACHE since the
# last prefetch_option_chains(), under the same lock.
_OPTION_CHAIN_DEMAND: set[tuple[str, date]] = set()
# A refresh needs about 70 chains at once. Measured against Yahoo: 2.4 s at 8
# parallel requests, 1.5 s at 16, 1.2 s at 24, no failures at any of them.
# 16 takes most of the gain without pushing the free endpoint harder than needed.
_OPTION_CHAIN_PREFETCH_WORKERS = 16


def _fetch_option_chain(
    pair: tuple[str, date],
) -> tuple[tuple[str, date], marketdata.OptionChainSnapshot | None, str | None]:
    """One chain fetch. A failure comes back as ``(pair, None, warning)``;
    callers read that as unavailable, never as a stale or invented value."""
    ticker, expiry = pair
    try:
        text = marketdata.fetch_yahoo_option_chain(ticker, expiry)
        return pair, marketdata.parse_yahoo_option_chain(text, expiry, ticker=ticker), None
    except marketdata.MarketDataError as error:
        return pair, None, f"could not fetch option chain for {ticker} {expiry.isoformat()}: {error}"


def newest_option_marks(
    *sources: Sequence[tuple[str, float, date | None]],
) -> dict[str, tuple[float, date | None]]:
    """``{occ_symbol: (price, as-of date)}`` keeping, per contract, the price
    with the latest as-of date across every source given (each a sequence of
    ``(occ_symbol, last price, as-of date)``). An unknown date ranks oldest;
    on an equal date the later source wins, so the caller lists the source
    it trusts more last (the live chain after a broker Positions file).
    Prices are taken as given: never averaged, rounded or adjusted."""
    best: dict[str, tuple[float, date | None]] = {}
    for source in sources:
        for occ_symbol, price, as_of in source:
            current = best.get(occ_symbol)
            if current is None or (as_of or date.min) >= (current[1] or date.min):
                best[occ_symbol] = (price, as_of)
    return best


def open_option_mark_status(
    cycle: Cycle, marks: dict[str, tuple[float, date | None]], latest_session: date
) -> dict[str, Any]:
    """How trustworthy a cycle's open-option prices are, for the UI to say so:
    ``as_of`` the oldest price date among its open legs, ``unpriced`` legs
    with no price at all (valued at their whole premium), ``stale`` legs whose
    price predates ``latest_session`` (a newer close exists) or has no date."""
    open_legs = [leg for leg in cycle.legs if leg.is_open]
    priced = [marks[leg.occ_symbol] for leg in open_legs if leg.occ_symbol in marks]
    dates = [as_of for _, as_of in priced if as_of is not None]
    return {
        "open_option_marks_as_of": _iso(min(dates)) if dates else None,
        "open_option_legs_unpriced": len(open_legs) - len(priced),
        "open_option_legs_stale": sum(1 for _, as_of in priced if as_of is None or as_of < latest_session),
    }


def prefetch_option_chains() -> None:
    """Refresh together every chain the previous refresh read, ahead of the
    builds that read them one account and one card at a time.

    Without this each account's cards wait on their own small batches in turn,
    so 70-odd chains took 3-7 s even though they could run side by side. It
    only changes when a chain is fetched: entries keep their real fetch time
    and the same ``_LIVE_PRICE_TTL_SECONDS`` limit, and a pair that isn't
    needed any more drops out after one wasted fetch.
    """
    now = time.monotonic()
    today = date.today()
    with _OPTION_CHAIN_CACHE_LOCK:
        stale = sorted(
            pair
            for pair in _OPTION_CHAIN_DEMAND
            if pair[1] >= today
            and (pair not in _OPTION_CHAIN_CACHE or now - _OPTION_CHAIN_CACHE[pair][0] >= _LIVE_PRICE_TTL_SECONDS)
        )
        _OPTION_CHAIN_DEMAND.clear()
    if not stale:
        return
    with ThreadPoolExecutor(max_workers=min(_OPTION_CHAIN_PREFETCH_WORKERS, len(stale))) as pool:
        fetched = list(pool.map(_fetch_option_chain, stale))
    fetched_at = datetime.now(timezone.utc)
    with _OPTION_CHAIN_CACHE_LOCK:
        for pair, snapshot, warning in fetched:
            _OPTION_CHAIN_CACHE[pair] = (now, snapshot, warning, fetched_at)


@dataclass(frozen=True)
class LiveQuoteBatch:
    """One Yahoo quote response shared by every account (see
    ``AccountRegistry._prefetch_market_data``). ``fetched_at`` is
    ``time.monotonic()`` when the request started, and a Dashboard's price
    freshness counts from it, so sharing a batch can't make a price older than
    ``_LIVE_PRICE_TTL_SECONDS``."""

    prices: dict[str, float | None]
    warnings: tuple[str, ...]
    fetched_at: float

    def is_fresh(self) -> bool:
        return time.monotonic() - self.fetched_at < _LIVE_PRICE_TTL_SECONDS


class Dashboard:
    """Parses one or more exports once, then answers filtered queries.

    Several exports are combined into a single timeline with duplicate trades
    counted once, which is what lets a year-split set of downloads produce one
    seamless history instead of positions that appear to open or close out of
    nowhere at each file boundary.
    """

    # Quotes the registry fetched once for every account (None for a Dashboard
    # used on its own), and the CSP candidates the next batch should cover.
    _quote_batch: LiveQuoteBatch | None = None
    _candidate_quote_tickers: frozenset[str] | set[str] = frozenset()

    def __init__(
        self,
        csv_path: str | Sequence[str] | None = None,
        position_paths: str | Sequence[str] | None = None,
        account_number: str | None = None,
        opening_balance: tuple[date, float] | None = None,
        account_balances: Sequence[tuple[date, float]] = (),
    ):
        # A manual stand-in for a real, earlier Positions snapshot -- see
        # data/accounts.json's "opening_balances" (wheel/accounts.py's module
        # docstring) and _build_benchmark() below, the only place this is
        # used. Never touches self.snapshots or anything derived from it --
        # Total value, Capital deployed, and every other current-state figure
        # still come only from real, itemized Positions data.
        self.opening_balance = opening_balance
        # Every account value typed in accounts.json, for returns over a
        # selected date range (_build_account_return); the earliest one is
        # ``opening_balance``.
        self.account_balances = tuple(account_balances) or ((opening_balance,) if opening_balance else ())
        if csv_path is None:
            csv_path = discover_exports()
        paths = [csv_path] if isinstance(csv_path, str) else list(csv_path)

        if position_paths is None:
            position_paths = discover_position_snapshots()
        else:
            position_paths = [position_paths] if isinstance(position_paths, str) else list(position_paths)

        if not paths and not position_paths:
            raise ValueError("no broker export or position snapshot found; pass one explicitly")

        self.csv_paths = paths
        self.csv_path = paths[0] if paths else None  # kept for single-file callers
        if paths:
            self.transactions, self.reports, self.merge = parse_exports(paths)
            self.report = self.reports[0]
        else:
            # A positions-only account (no transaction history yet) is legitimate --
            # net worth still works, wheel-cycle figures are just all zero.
            self.transactions, self.reports, self.merge = [], [], MergeReport()
            self.report = ParseReport()
        self.all_cycles, self.engine = build_cycles(self.transactions)

        self.position_paths = position_paths
        self.snapshots, self.position_warnings = (
            load_snapshots(position_paths) if position_paths else ([], [])
        )
        if account_number and self.snapshots:
            # A single Positions export can list more than one real account
            # (e.g. a Fidelity "all accounts" download) even though this
            # Dashboard is scoped to one account -- see wheel.accounts, both
            # for a folder whose account is named in data/accounts.json and
            # for an auto-discovered, positions-only account that has no
            # folder at all. Once the caller has told us which account this
            # is, any other account's rows found in the same file(s) must
            # never be blended in or silently shown in its place.
            other_numbers = sorted(
                {snapshot.account_number for snapshot in self.snapshots if snapshot.account_number != account_number}
            )
            self.snapshots = [s for s in self.snapshots if s.account_number == account_number]
            if other_numbers:
                self.position_warnings = self.position_warnings + [
                    "ignored Positions rows for account(s) "
                    + ", ".join(other_numbers)
                    + f", this dashboard is scoped to account {account_number}"
                ]
        self._net_worth = self._build_net_worth()
        self._benchmark = self._build_benchmark()
        # Lazily populated on the first build() call and reused for
        # _LIVE_PRICE_TTL_SECONDS at a time, not once per Dashboard instance --
        # this Dashboard object is reused for the registry's whole lifetime
        # (many page loads over hours or days), and a live price actually
        # moves through the session, unlike a daily close. The TTL keeps
        # repeated filter changes / Combined's six-plus per-account builds
        # from each paying for their own fetch, without freezing the mark at
        # whatever it was on the first request after the last data-file-
        # triggered rebuild.
        self._price_cache: dict[str, float | None] | None = None
        self._price_cache_at: float = 0.0
        # Prior trading day's close per ticker, filled in beside _price_cache --
        # the "Last Close %" column of the Open option positions table.
        self._prev_closes: dict[str, float | None] = {}
        self._price_warnings: list[str] = []
        # The _price_cache_at generation the price-derived caches below were
        # last built against -- see the comment further down where they're
        # declared for why this exists (in short: _current_prices() now
        # refreshes on its own TTL, and these must not go on quietly reusing
        # a mark from several refreshes ago just because they're non-None).
        self._price_marked_at: float | None = None
        # Lazily built on the first build() call too -- it needs current_prices,
        # which needs the same network fetch _price_cache above is guarding
        # against repeating, so it can't be computed any earlier than that.
        self._wheel_return: dict[str, Any] | None = None

        # Best-effort issuer name per ticker, for the Trade Log summary only.
        # Option descriptions are the most standardized and by far the most
        # numerous, so only they feed the vote -- dividend/ledger prose stays out.
        name_votes: dict[str, Counter] = {}
        for transaction in self.transactions:
            if not transaction.is_option:
                continue
            name = company_name_from_description(transaction.description, transaction.underlying)
            if name:
                name_votes.setdefault(transaction.underlying, Counter())[name] += 1
        self._company_names = {
            ticker: votes.most_common(1)[0][0] for ticker, votes in name_votes.items()
        }
        # Filter-independent (built from all_cycles), so cached across build()
        # calls that land within the same _current_prices() TTL window --
        # invalidated (see build()) whenever that refreshes, since every one
        # of these is marked to current_prices and would otherwise go on
        # showing the first live price this Dashboard instance ever fetched,
        # forever, no matter how many refreshes _current_prices() itself does.
        self._trade_log: dict[str, Any] | None = None
        self._open_hedges: list[dict[str, Any]] | None = None
        self._open_positions: list[dict[str, Any]] | None = None
        self._cc_candidates: list[dict[str, Any]] | None = None
        self._csp_candidates: list[dict[str, Any]] | None = None
        # {TICKER: CSP TO ENTER payload}: built once per price refresh and
        # read by every surface, so they can only ever agree.
        self._csp_to_enter: dict[str, dict[str, Any]] | None = None
        self._support_risk: dict[str, dict[str, Any]] | None = None
        # _cycle_metrics (below) is called 2-3 times per cycle per build --
        # the cycle list, the trade log, and the hedge banner each want it --
        # always with the same (cycle, through, current_price, dividends)
        # for a given cycle within one build. Caching by that exact key
        # skips redoing the same cycle_metrics()/roll_chains() work, and
        # correctly recomputes if any of those inputs ever does differ.
        self._cycle_metrics_cache: dict[tuple[str, date, float | None, float], Any] = {}

    # ---- market data ----

    def _held_tickers(self) -> list[str]:
        """Every ticker with open shares *or* an open option leg -- the latter so
        a pure cash-secured-put wheel (no shares yet) still gets a current mark
        for the Open option positions table and the hedge banner."""
        return sorted(
            {
                cycle.underlying
                for cycle in self.all_cycles
                if any(lot.remaining > 1e-9 for lot in cycle.share_lots)
                or any(leg.is_open for leg in cycle.legs)
            }
        )

    def live_prices_expired(self) -> bool:
        return self._price_cache is None or time.monotonic() - self._price_cache_at >= _LIVE_PRICE_TTL_SECONDS

    def live_quote_tickers(self) -> set[str]:
        """Every ticker this dashboard's next price refresh will ask Yahoo to
        quote: what it holds, plus the CSP candidates its last refresh priced
        (unknown before its first refresh, which then quotes them itself)."""
        return set(self._held_tickers()) | self._candidate_quote_tickers

    def adopt_quote_batch(self, batch: LiveQuoteBatch) -> None:
        """Use ``batch`` for the next price refresh, and make that refresh happen
        now so every account in a build reads the same quotes."""
        self._quote_batch = batch
        self._price_cache = None

    def _live_quotes(self, tickers: Sequence[str], now: float) -> tuple[dict[str, float | None], list[str], float]:
        """``(prices, warnings, time quoted)`` from the shared batch when it is
        still fresh and covers every ticker, else from Yahoo directly."""
        batch = self._quote_batch
        if batch is not None and batch.is_fresh() and set(tickers) <= batch.prices.keys():
            return {ticker: batch.prices[ticker] for ticker in tickers}, list(batch.warnings), batch.fetched_at
        prices, warnings = marketdata.get_last_prices(tickers)
        return prices, warnings, now

    def _current_prices(self) -> dict[str, float | None]:
        """Live last-trade price for every ticker this dashboard holds open
        shares or an open option leg in, falling back to the latest completed
        session's close for any ticker the live quote can't answer.

        Cached for ``_LIVE_PRICE_TTL_SECONDS``, not once per Dashboard
        instance -- see the comment in __init__. A ticker whose every fetch
        fails yields ``None`` for that ticker only (wheel.marketdata never
        raises), which flows through to that cycle's stock_unrealized_pl as
        "unavailable," not a crash.

        Two passes for the daily-close series so the common case pays nothing
        for threads: first resolve every ticker that a fresh cache or the
        in-process memo can answer without network (``local_only=True``),
        then fan the genuine misses -- typically only the first build after a
        trading session closes -- out across a thread pool, since each is an
        independent network round trip (its own URL, its own cache file under
        ``data/prices/``). A cold pull of a few dozen tickers one at a time
        turned a single-digit-second page load into a multi-second one;
        spinning the pool up when there is nothing to fetch was itself
        costing ~1.5s per Combined build. The live quotes on top of that are
        one extra batched HTTP round trip for the whole ticker list, not
        per-ticker.
        """
        now = time.monotonic()
        if not self.live_prices_expired():
            return self._price_cache

        tickers = self._held_tickers()
        prev: dict[str, float | None] = {}
        warnings: list[str] = []
        misses: list[str] = []

        def _record(ticker: str, points) -> None:
            # The latest *completed* session's close (see wheel.marketdata's
            # session-aware staleness) -- "prev" now that the live quote below
            # is the actual current mark, and the fallback current mark itself
            # when no live quote is available for this ticker.
            prev[ticker] = points[-1].close if points else None

        for ticker in tickers:
            local = marketdata.get_price_series(ticker, local_only=True)
            if local is None:
                misses.append(ticker)
                continue
            points, ticker_warnings = local
            warnings.extend(ticker_warnings)
            _record(ticker, points)

        if misses:
            with ThreadPoolExecutor(max_workers=min(8, len(misses))) as pool:
                for ticker, (points, ticker_warnings) in zip(misses, pool.map(marketdata.get_price_series, misses)):
                    warnings.extend(ticker_warnings)
                    _record(ticker, points)

        live, live_warnings, quoted_at = self._live_quotes(tickers, now)
        warnings.extend(live_warnings)
        prices: dict[str, float | None] = {
            ticker: live.get(ticker) if live.get(ticker) is not None else prev.get(ticker)
            for ticker in tickers
        }

        self._price_cache = prices
        self._price_cache_at = quoted_at
        self._prev_closes = prev
        self._price_warnings = warnings
        return prices

    def _unpriced_share_warnings(self, current_prices: dict[str, float | None]) -> list[str]:
        """One line per held ticker with no price: its unrealized P/L counts as
        $0 in the totals, which must not look like a real zero."""
        unpriced = sorted(
            {
                cycle.underlying
                for cycle in self.all_cycles
                if current_prices.get(cycle.underlying) is None
                and any(lot.remaining > 1e-9 for lot in cycle.share_lots)
            }
        )
        return [
            f"{ticker} has no price right now, so its unrealized gain or loss is missing from the totals"
            for ticker in unpriced
        ]

    def _price_stats(self, tickers: Sequence[str]) -> dict[str, dict[str, float | None]]:
        """Per-ticker ``{"last", "vol_annual_pct", "price_position"}`` -- the same
        two-pass fetch ``_current_prices`` documents (cache/memo first, then a
        thread pool for misses), for an arbitrary list. The CSP-candidates
        recommender wants a current mark *and* two shape features for tickers
        this account is no longer in, so they aren't in ``_current_prices``'s
        set. Fetch warnings append to ``self._price_warnings``.

        * ``last`` -- the live last-trade price when the quote fetch answers
          for this ticker, falling back to its latest completed session's
          close otherwise (see :func:`wheel.marketdata.get_last_prices`).
        * ``vol_annual_pct`` -- stdev of the last ~30 daily log returns,
          annualized (x sqrt(252)); "how much premium is on the table."
        * ``price_position`` -- where the last close sits in the trailing
          ~1y range, 0 (at the low) to 1 (at the high); flags a falling knife.
          Computed off the daily-close series, not the live price -- a shape
          stat, not a precise current-price readout.
        """
        out: dict[str, dict[str, float | None]] = {}
        misses: list[str] = []

        def _compute(ticker: str, points) -> None:
            if not points:
                out[ticker] = {"last": None, "vol_annual_pct": None, "price_position": None}
                return
            closes = [p.close for p in points]
            last = closes[-1]
            vol = None
            window = [c for c in closes[-31:] if c > 0]
            if len(window) >= 6:
                rets = [math.log(window[i] / window[i - 1]) for i in range(1, len(window))]
                if len(rets) >= 5:
                    vol = statistics.pstdev(rets) * math.sqrt(252) * 100.0
            year = closes[-252:]
            pos = None
            if len(year) >= 20:
                lo, hi = min(year), max(year)
                if hi - lo > 1e-9:
                    pos = (last - lo) / (hi - lo)
            out[ticker] = {
                "last": last,
                "vol_annual_pct": round(vol, 1) if vol is not None else None,
                "price_position": round(pos, 3) if pos is not None else None,
            }

        for ticker in tickers:
            local = marketdata.get_price_series(ticker, local_only=True)
            if local is None:
                misses.append(ticker)
                continue
            points, warns = local
            self._price_warnings.extend(warns)
            _compute(ticker, points)
        if misses:
            with ThreadPoolExecutor(max_workers=min(8, len(misses))) as pool:
                for ticker, (points, warns) in zip(misses, pool.map(marketdata.get_price_series, misses)):
                    self._price_warnings.extend(warns)
                    _compute(ticker, points)

        self._candidate_quote_tickers = set(tickers)
        live, live_warnings, _ = self._live_quotes(tickers, time.monotonic())
        self._price_warnings.extend(live_warnings)
        for ticker, price in live.items():
            if price is not None and ticker in out:
                out[ticker]["last"] = price
        return out

    def _dividend_history(self) -> dict[str, list[marketdata.DividendEvent]]:
        """Yahoo's ex-dates and cash per share for every ticker this account
        was paid a dividend on (``marketdata.get_dividend_history``,
        disk-cached), used to split each payment between a wheel and shares
        held outside it. Fetched once per Dashboard; fetch warnings append to
        ``self._price_warnings``. A ticker missing here falls back to the
        payment-date rule (see ``metrics.dividend_allocations_by_cycle``)."""
        cached = getattr(self, "_dividend_history_memo", None)
        if cached is not None:
            return cached
        tickers = sorted({t.underlying for t in cf.dividend_transactions(self.transactions) if t.underlying})
        history: dict[str, list[marketdata.DividendEvent]] = {}
        if tickers:
            history, warnings = marketdata.get_dividend_history(tickers)
            self._price_warnings.extend(warnings)
        self._dividend_history_memo = history
        return history

    def _option_expirations(self, tickers: Sequence[str]) -> dict[str, list[date]]:
        """Per-ticker known/listed option expiration dates
        (``marketdata.get_option_expirations``, disk-cached) -- lets Min Roll
        Premium (Recommended buy-to-close / Assignment risk) price a roll
        against a real expiration instead of an assumed weekly Friday for a
        monthly-only name. Fetch warnings append to ``self._price_warnings``.
        """
        fetched, warns = marketdata.get_option_expirations(sorted({t for t in tickers if t}))
        self._price_warnings.extend(warns)
        return fetched

    def _fundamentals(self, tickers: Sequence[str]) -> dict[str, dict[str, Any]]:
        """Per-ticker ``{"type", "market_cap_b", "avg_vol_10d_m",
        "earnings_date"}`` for the CSP- / CC-candidate filters.

        Fetched from Yahoo and cached (``marketdata.get_fundamentals``), then
        overlaid with the hand-maintained ``data/fundamentals.json`` and
        ``data/earnings.json`` -- a non-``None`` field there wins, so a wrong
        or missing fetched value can always be corrected by hand without
        having to fill the rest in. Fetch warnings append to
        ``self._price_warnings``.
        """
        fetched, warns = marketdata.get_fundamentals(sorted({t for t in tickers if t}))
        self._price_warnings.extend(warns)
        fund_overrides = load_fundamentals()
        earn_overrides = load_earnings()

        out: dict[str, dict[str, Any]] = {}
        for ticker in tickers:
            f = fetched.get(ticker)
            row: dict[str, Any] = {
                "type": f.kind if f else None,
                "market_cap_b": f.market_cap_b if f else None,
                "avg_vol_10d_m": f.avg_vol_10d_m if f else None,
                "earnings_date": f.earnings_date if f else None,
            }
            for key, value in (fund_overrides.get(ticker) or {}).items():
                if key in row and value is not None:
                    row[key] = value
            if ticker in earn_overrides:
                row["earnings_date"] = earn_overrides[ticker]
            out[ticker] = row
        return out

    # ---- metadata ----

    @property
    def first_date(self) -> date | None:
        return min((t.event_date for t in self.transactions), default=None)

    @property
    def last_date(self) -> date | None:
        return max((t.event_date for t in self.transactions), default=None)

    def available_tickers(self) -> list[str]:
        """Tickers the engine actually trades.

        Built from trade rows only -- a ledger also carries dividends and
        collateral marks, whose symbol column holds money-market codes and CUSIPs
        that would otherwise show up as filterable tickers.
        """
        return sorted(
            {
                transaction.underlying
                for transaction in self.transactions
                if transaction.action in TRADE_ACTIONS and transaction.underlying
            }
        )

    # ---- net worth & benchmark ----
    #
    # Both are computed once in __init__, independent of Filters -- a position
    # snapshot is a fact about a moment in time, not a slice of the transaction
    # window, so it is copied verbatim into every build() result regardless of
    # the ticker/date/status filters in play.

    def _build_net_worth(self) -> dict[str, Any]:
        if not self.snapshots:
            return {
                "available": False,
                "warnings": list(self.position_warnings)
                + [
                    "Add a Fidelity Portfolio Positions export for this account to see what "
                    "it holds and what it is worth."
                ],
                "snapshot_files": [],
            }

        latest_by_account = latest_snapshot_per_account(self.snapshots)
        warnings = list(self.position_warnings)
        if len(latest_by_account) > 1:
            warnings.append(
                "multiple account numbers found in one dataset ("
                + ", ".join(sorted(latest_by_account))
                + "); showing the most recently seen, put each account in its own "
                "folder under data/ to keep them separate"
            )
        latest = max(latest_by_account.values(), key=lambda snapshot: snapshot.as_of)
        as_of_day = latest.as_of.date()

        # Cash the ledger already knows about that this Positions snapshot
        # predates -- an assignment/call-away posts to the transaction history
        # on the next business day, two calendar days late across a weekend,
        # so a snapshot taken right around expiry can look stale by that same
        # money days after it has actually already arrived (see
        # _not_yet_in_snapshot for the date rule). `amount` is the
        # authoritative net cash flow for every row (already net of
        # commissions and fees), so this sum is an exact answer, not an
        # estimate. Compared to `total_value` below to flag it only when it is
        # large enough to matter.
        cash_pending_since_snapshot = round(
            sum(t.amount for t in self.transactions if _not_yet_in_snapshot(t, as_of_day)), 2
        )

        wheel_tickers = {cycle.underlying for cycle in self.all_cycles}
        capital_series = (
            portfolio_capital_series(self.all_cycles, as_of_day) if self.all_cycles else []
        )
        wheel_capital_deployed = capital_series[-1].total if capital_series else 0.0
        if capital_series and capital_series[-1].day < as_of_day:
            warnings.append(
                "wheel capital deployed is carried forward from the last transaction "
                f"activity on {capital_series[-1].day}, prior to the snapshot date {as_of_day}"
            )

        # How much of the account's *equity* market value the transaction-
        # history model has no real share lot for at all -- a position bought
        # before every loaded export begins, with nothing since but maybe a
        # stray dividend-reinvestment fraction of a share. The Positions
        # snapshot still reports its full market value in `equity_value` (and
        # therefore `total_value`), but with no real share count to attach a
        # cost basis to, `wheel_capital_deployed` counts essentially none of
        # it -- the single biggest reason "Capital at risk" can undercount
        # `total_value` by a wide margin even for a fully-tracked
        # wheel. Compared per ticker so a *partially* tracked position (e.g.
        # 30 of 60 real shares visible) only contributes its untracked
        # fraction, not the whole position.
        tracked_shares: dict[str, float] = {}
        for cycle in self.all_cycles:
            for lot in cycle.share_lots:
                tracked_shares[cycle.underlying] = tracked_shares.get(cycle.underlying, 0.0) + lot.remaining
        untracked_equity_value = 0.0
        for row in latest.rows:
            if row.kind != EQUITY or not row.quantity or not row.current_value:
                continue
            untracked_shares = max(row.quantity - tracked_shares.get(row.symbol, 0.0), 0.0)
            untracked_equity_value += row.current_value * (untracked_shares / row.quantity)

        account_history = sorted(
            (s for s in self.snapshots if s.account_number == latest.account_number),
            key=lambda snapshot: snapshot.as_of,
        )

        timeline = [
            {
                "as_of": snapshot.as_of.date().isoformat(),
                "total_value": _money(snapshot.total_value),
                "cash_total": _money(snapshot.cash_total),
            }
            for snapshot in account_history
        ]
        # A configured opening balance (data/accounts.json's "opening_balances")
        # that reaches earlier than any real snapshot -- same splice as
        # _build_benchmark()'s `series`, so the Capital deployed chart's
        # Cash + Unrealized shading has a starting point to draw from too, not
        # just the growth-over-time comparison. Booked entirely as cash, since
        # a single manual balance carries no real cash/equity split, and
        # flagged `estimated` so the frontend can render it distinctly (the
        # same dashed/faded "this figure is a guess" treatment already used
        # for an estimated capital band) rather than silently blending a
        # guess in among real, itemized Positions data.
        if account_history and self.opening_balance and self.opening_balance[0] < account_history[0].as_of.date():
            opening_day, opening_value = self.opening_balance
            timeline.insert(
                0,
                {
                    "as_of": opening_day.isoformat(),
                    "total_value": _money(opening_value),
                    "cash_total": _money(opening_value),
                    "estimated": True,
                },
            )

        return {
            "available": True,
            "warnings": warnings,
            "snapshot_files": [
                {"name": s.source, "as_of": s.as_of.isoformat(), "as_of_source": s.as_of_source}
                for s in self.snapshots
            ],
            "account_number": latest.account_number,
            "account_name": latest.account_name,
            "as_of": latest.as_of.isoformat(),
            "total_value": _money(latest.total_value),
            "cash_total": _money(latest.cash_total),
            "equity_value": _money(latest.equity_value),
            "option_value": _money(latest.option_value),
            "cost_basis_known_total": _money(latest.cost_basis_known_total),
            "cost_basis_unknown_rows": latest.cost_basis_unknown_rows,
            "wheel_capital_deployed": _money(wheel_capital_deployed),
            "untracked_equity_value": _money(untracked_equity_value),
            "cash_pending_since_snapshot": _money(cash_pending_since_snapshot),
            "positions": [
                {
                    "symbol": row.symbol,
                    "description": row.description,
                    "kind": row.kind,
                    "quantity": row.quantity,
                    "current_value": _money(row.current_value),
                    "cost_basis_total": _money(row.cost_basis_total),
                    "account_type": row.account_type,
                    "in_wheel_history": bool(row.underlying) and row.underlying in wheel_tickers,
                }
                for row in latest.rows
            ],
            "timeline": timeline,
        }

    def _build_benchmark(self) -> dict[str, Any]:
        if not self.snapshots:
            return {
                "available": False,
                "warnings": [
                    "Add a Fidelity Portfolio Positions export for this account to compare "
                    "its growth against an index."
                ],
            }

        primary_account = latest_snapshot(self.snapshots).account_number
        account_snapshots = sorted(
            (s for s in self.snapshots if s.account_number == primary_account),
            key=lambda snapshot: snapshot.as_of,
        )

        # The opening point this comparison measures from: a real, earlier
        # snapshot if two or more are on file, or `self.opening_balance` --
        # data/accounts.json's "opening_balances" -- standing in for one that
        # isn't. The configured value also wins over the earliest real
        # snapshot when its own date comes first, stretching the comparison
        # window further back than the Positions export history alone would
        # allow (a later real "opening" is strictly worse than an earlier
        # configured one).
        earliest_real = account_snapshots[0].as_of.date()
        if self.opening_balance and self.opening_balance[0] < earliest_real:
            opening_day, opening_value = self.opening_balance
            opening_label = "Starting value you entered"
            opening_source = "accounts.json"
        elif len(account_snapshots) >= 2:
            opening_day = earliest_real
            opening_value = account_snapshots[0].total_value
            opening_label = "Opening balance (first available snapshot)"
            opening_source = account_snapshots[0].source
        else:
            return {
                "available": False,
                "warnings": [
                    "Two Portfolio Positions exports taken on different dates are needed to "
                    "work out a return, and only one is on file so far. Add a second export."
                ],
            }

        events, warnings = bm.external_cashflows(self.transactions)
        as_of = account_snapshots[-1].as_of.date()

        # The tracked transaction history rarely reaches back to when the account
        # was first funded, so the account's value at the opening day (real or
        # configured) stands in for an investment made on that date. Without
        # it, XIRR would see only cash moved after that point and ignore whatever
        # balance was already in place -- understating invested capital, or with
        # no external transfers on record at all, making the return uncomputable.
        opening_event = bm.CashFlowEvent(
            date=opening_day,
            amount=opening_value,
            label=opening_label,
            source=opening_source,
            kind="OPENING_BALANCE",
        )
        all_events = [opening_event] + [
            # Money moved after the ending value was taken isn't in that value.
            event for event in events if opening_day < event.date <= as_of
        ]

        valuation_dates = sorted({opening_day, *(snapshot.as_of.date() for snapshot in account_snapshots)})
        actual_terminal_value = account_snapshots[-1].total_value

        # One replay per benchmark index, all against the same cash-flow timing.
        index_values: dict[str, dict[date, float | None]] = {}
        benchmark_entries: list[dict[str, Any]] = []
        for ticker in BENCHMARK_TICKERS:
            points, index_warnings = marketdata.get_price_series(ticker)
            warnings.extend(index_warnings)
            values = bm.simulate_benchmark_series(
                all_events,
                valuation_dates,
                lambda day, _points=points: marketdata.price_on_or_before(_points, day),
            )
            index_values[ticker] = values
            index_result = bm.compare_to_benchmark(
                all_events, actual_terminal_value, values.get(as_of), as_of
            )
            benchmark_entries.append(
                {
                    "name": ticker,
                    "terminal_value": _money(index_result.benchmark_terminal_value),
                    "xirr_pct": _money(index_result.benchmark_xirr_pct),
                    "return_pct": _money(
                        bm.headline_return(index_result.benchmark_xirr_pct, opening_day, as_of)[0]
                    ),
                    "value_added": _money(index_result.value_added),
                }
            )

        primary = BENCHMARK_TICKERS[0]
        result = bm.compare_to_benchmark(
            all_events, actual_terminal_value, index_values[primary].get(as_of), as_of
        )

        return_pct, annualized = bm.headline_return(result.actual_xirr_pct, opening_day, as_of)

        def _series_point(day: date, actual: float) -> dict[str, Any]:
            point = {"as_of": day.isoformat(), "actual_value": _money(actual)}
            # Legacy key = the primary index; one extra key per additional index.
            point["benchmark_value"] = _money(index_values[primary].get(day))
            for ticker in BENCHMARK_TICKERS[1:]:
                point[f"benchmark_value_{ticker.lower()}"] = _money(index_values[ticker].get(day))
            return point

        series = [_series_point(s.as_of.date(), s.total_value) for s in account_snapshots]
        if opening_day < earliest_real:
            # A configured opening point that reaches earlier than any real
            # snapshot -- give the growth-over-time chart a starting point to
            # draw from too, not just the return math above.
            series.insert(0, _series_point(opening_day, opening_value))

        return {
            "available": True,
            "warnings": warnings,
            "as_of": as_of.isoformat(),
            "cash_flow_events": [
                {
                    "date": event.date.isoformat(),
                    "amount": _money(event.amount),
                    "label": event.label,
                    "kind": event.kind,
                }
                for event in all_events
            ],
            "period_start": opening_day.isoformat(),
            "actual": {
                "terminal_value": _money(result.actual_terminal_value),
                "xirr_pct": _money(result.actual_xirr_pct),
                "return_pct": _money(return_pct),
                "return_annualized": annualized,
            },
            "benchmark": benchmark_entries[0],
            "benchmarks": benchmark_entries,
            "value_added": _money(result.value_added),
            "series": series,
        }

    def _build_account_return(self, start: date | None, end: date | None) -> dict[str, Any]:
        """The whole account's money-weighted return over the page's date
        range (``Filters.start``/``end``), or over everything on file with no
        range selected. Ticker and status filters don't apply: account values
        exist only for the whole account.

        A range whose first or last day has no account value on file is
        unavailable, with that day in ``missing_value_on``: the value is never
        estimated and no other period is passed off as the selected one.
        ``since_first_value`` always carries the longest period that can be
        measured, labeled with its own dates.
        """
        if not self.snapshots or not self.transactions:
            return {"available": False, "missing_value_on": None}
        primary_account = latest_snapshot(self.snapshots).account_number
        # A broker file's own value wins over one typed for the same day.
        by_day = {
            day: bm.AccountBalance(day, amount, "accounts.json") for day, amount in self.account_balances
        }
        for snapshot in sorted(self.snapshots, key=lambda item: item.as_of):
            if snapshot.account_number == primary_account:
                day = snapshot.as_of.date()
                by_day[day] = bm.AccountBalance(day, snapshot.total_value, "Positions file")
        balances = list(by_day.values())
        flows, _ = bm.external_cashflows(self.transactions)
        first_activity = min(t.event_date for t in self.transactions)

        def measure(window: bm.ReturnWindow, range_selected: bool) -> dict[str, Any]:
            opening, closing = window.opening, window.closing
            events = [
                bm.CashFlowEvent(opening.day, opening.value, "Account value", opening.source, "OPENING_BALANCE")
            ] + [event for event in flows if opening.day < event.date <= closing.day]
            return bm.account_return(events, closing.value, closing.day, range_selected=range_selected)

        range_selected = start is not None or end is not None
        whole = bm.return_window(balances, None, None, first_activity)
        since_first_value = measure(whole, False) if whole.opening is not None else None
        window = bm.return_window(balances, start, end, first_activity)
        if window.opening is not None:
            result = measure(window, range_selected)
        else:
            result = {
                "available": False,
                "range_selected": range_selected,
                "missing_value_on": _iso(window.missing),
            }
        return {**result, "since_first_value": since_first_value}

    def _wheel_valuation(
        self, index_points: Sequence[Any], index_live_price: float | None
    ) -> tuple[date, Any]:
        """``(valuation date, index price lookup)`` for the wheel comparison.

        The shares are marked at their latest price, so the index has to be
        priced at the same moment: its live price when there is one, else its
        latest close. Never before the last trade.
        """
        valuation_date = max(
            [
                day
                for day in (
                    self.last_date,
                    index_points[-1].day if index_points else None,
                    marketdata.latest_price_day() if index_live_price is not None else None,
                )
                if day
            ]
            or [date.today()]
        )

        def price(day: date):
            if index_live_price is not None and day >= valuation_date:
                return marketdata.PricePoint(day, index_live_price)
            return marketdata.price_on_or_before(index_points, day)

        return valuation_date, price

    def _build_wheel_return(
        self,
        current_prices: dict[str, float],
        *,
        option_mark_prices: dict[str, float] | None = None,
        index_prices: dict[str, float | None] | None = None,
    ) -> dict[str, Any]:
        """Money-weighted (XIRR) return isolated to just the wheel -- see
        ``wheel.metrics.wheel_cash_flow_events``/``wheel_terminal_value`` for
        what counts and why (option legs and assignment-sourced share lots
        only; every other holding in the account -- buy-and-hold ETFs,
        non-wheel stock, dividends -- is excluded, unlike ``_build_benchmark``'s
        whole-account figure, which only sees a single terminal total_value
        with no notion of "which dollars are wheel dollars").

        Also replays the wheel's own cash-flow timing into SPY -- the same
        technique ``_build_benchmark`` uses for the whole account -- so "did
        the wheel beat buy-and-hold SPY" has a direct answer isolated from
        whatever else (buy-and-hold ETFs, other stock) sits in the same
        account. A whole-account XIRR ahead of or behind SPY doesn't answer
        that question by itself: it's diluted by every non-wheel dollar in
        the account too.

        Uses ``self.all_cycles`` -- every cycle ever built from this
        account's full history -- independent of whatever ticker/date
        filters are active on this particular ``build()`` call, the same
        "fact about a moment in time, not a slice of the transaction window"
        reasoning ``_build_net_worth``/``_build_benchmark`` already follow.
        """
        events = wheel_cash_flow_events(self.all_cycles)
        if len(events) < 2:
            return {
                "available": False,
                "warnings": [
                    "not enough wheel activity yet to compute a return, need at least one "
                    "full open/close (or assignment) on record"
                ],
            }

        cash_flow_events = [
            bm.CashFlowEvent(date=event_date, amount=amount, label=label, source="wheel", kind="WHEEL")
            for event_date, amount, label in events
        ]

        warnings: list[str] = []
        benchmark_entries: list[dict[str, Any]] = []
        result = None
        start = min(event.date for event in cash_flow_events)
        valuation_date = None
        for ticker in BENCHMARK_TICKERS:
            points, index_warnings = marketdata.get_price_series(ticker)
            warnings.extend(index_warnings)
            index_date, price = Dashboard._wheel_valuation(self, points, (index_prices or {}).get(ticker))
            if valuation_date is None:
                valuation_date = index_date
                terminal_value = wheel_terminal_value(
                    self.all_cycles, valuation_date, current_prices, option_mark_prices
                )
            unavailable_reason = None
            index_terminal = None
            if bm.replay_goes_negative(cash_flow_events, price):
                unavailable_reason = (
                    f"Not compared with {ticker}: this wheel took out more money than the same "
                    f"dollars in {ticker} would have held at the time."
                )
            else:
                index_terminal = bm.simulate_benchmark(cash_flow_events, valuation_date, price)
            index_result = bm.compare_to_benchmark(
                cash_flow_events, terminal_value, index_terminal, valuation_date
            )
            if result is None:
                result = index_result  # the primary index drives the headline
            benchmark_entries.append(
                {
                    "name": ticker,
                    "terminal_value": _money(index_result.benchmark_terminal_value),
                    "xirr_pct": _money(index_result.benchmark_xirr_pct),
                    "return_pct": _money(
                        bm.headline_return(index_result.benchmark_xirr_pct, start, valuation_date)[0]
                    ),
                    "value_added": _money(index_result.value_added),
                    "unavailable_reason": unavailable_reason,
                }
            )

        if result.actual_xirr_pct is None:
            return {
                "available": False,
                "warnings": [
                    "wheel cash flows don't yet have enough sign variation (money in AND "
                    "money out) to solve for a rate, typically means every tracked "
                    "position is still open"
                ],
            }

        return_pct, annualized = bm.headline_return(result.actual_xirr_pct, start, valuation_date)
        payload: dict[str, Any] = {
            "available": True,
            "warnings": warnings,
            "as_of": valuation_date.isoformat(),
            "period_start": start.isoformat(),
            "terminal_value": _money(result.actual_terminal_value),
            "xirr_pct": _money(result.actual_xirr_pct),
            "return_pct": _money(return_pct),
            "return_annualized": annualized,
            "cash_flow_events": [
                {"date": event.date.isoformat(), "amount": _money(event.amount), "label": event.label}
                for event in sorted(cash_flow_events, key=lambda event: event.date)
            ],
            "benchmark": benchmark_entries[0],
            "benchmarks": benchmark_entries,
            "value_added": _money(result.value_added),
        }
        return payload

    def _build_trade_log(self, current_prices: dict[str, float | None]) -> dict[str, Any]:
        """One entry per wheel (``all_cycles``), each with its whole-history
        transaction ledger -- deliberately independent of any ticker/date/status
        filter, the same "a wheel is a historical unit" reasoning
        ``_build_wheel_return`` / ``_build_net_worth`` follow.

        Every option row is attributed via the engine's own legs/closes, not
        by replaying raw transactions against a date span -- exact even when
        the engine legally closes one cycle and opens the next on the same
        day -- see ``_trade_log_entry``. Only share/dividend rows still need
        the underlying + inclusive-date-span filter, since shares aren't an
        engine structure.
        """
        through = self.last_date or date.today()
        dividend_allocations = dividend_allocations_by_cycle(
            self.all_cycles, self.transactions, self._dividend_history(), self._untracked_shares_by_cycle()
        )
        dividends = {
            cycle_id: round(sum(allocation.amount for allocation in allocations), 2)
            for cycle_id, allocations in dividend_allocations.items()
        }
        option_marks = self._option_marks()
        option_mark_prices = {occ: price for occ, (price, _) in option_marks.items()}
        latest_session = marketdata.latest_completed_session()
        chain_quotes = self._directional_chain_quotes()

        by_underlying: dict[str, list[Cycle]] = {}
        for cycle in self.all_cycles:
            by_underlying.setdefault(cycle.underlying, []).append(cycle)

        # A corporate action renamed one ticker into another mid-campaign (see
        # WheelEngine._merge_renamed_cycle): the engine folded both into the new
        # ticker's cycle, so the raw-transaction filter below has to accept the
        # old ticker's rows too or the pre-rename legs go missing.
        former_of: dict[str, set[str]] = {}
        for old, new in getattr(self.engine, "_ticker_alias", {}).items():
            former_of.setdefault(new, set()).add(old)

        # A genuine time overlap between two same-ticker cycles is a data-
        # quality anomaly worth flagging -- row attribution itself no longer
        # depends on it (every wheel is engine-attributed, see
        # _trade_log_entry), but it's still unusual enough to call out.
        warnings: list[str] = []
        for group in by_underlying.values():
            ordered = sorted(group, key=lambda cycle: cycle.start_date)
            for prev, nxt in zip(ordered, ordered[1:]):
                if prev.end_date is not None and nxt.start_date < prev.end_date:
                    warnings.append(
                        f"{prev.underlying}: cycles {prev.cycle_id} and {nxt.cycle_id} overlap in time"
                    )

        ordered_cycles = sorted(self.all_cycles, key=lambda cycle: (cycle.start_date, cycle.underlying))
        untracked_by_cycle = self._untracked_shares_by_cycle()
        broker_share_costs = self._broker_share_costs_by_symbol()
        exit_chains = self._cc_exit_chains(current_prices, untracked_by_cycle)
        resistance_by_ticker = self._profit_target_resistance(untracked_by_cycle)
        cc_exit_fees = self._cc_exit_fee_model()
        # One stamp for the whole build: every wheel's CC TO EXIT, and every
        # table that copies it, reports the same calculation time.
        cc_exit_calculated_at = datetime.now(timezone.utc)
        wheels = [
            _trade_log_entry(
                cycle,
                self.transactions,
                through,
                name=self._company_names.get(cycle.underlying),
                dividend_allocations=dividend_allocations.get(cycle.cycle_id, ()),
                dividends=dividends.get(cycle.cycle_id, 0.0),
                current_price=current_prices.get(cycle.underlying),
                also_tickers=former_of.get(cycle.underlying, frozenset()),
                metrics_cache=self._cycle_metrics_cache,
                option_mark_prices=option_mark_prices,
                untracked_shares=untracked_by_cycle.get(cycle.cycle_id, 0.0),
                untracked_cost_per_share=self._untracked_cost_per_share(cycle, broker_share_costs),
                exit_chain=exit_chains.get(cycle.cycle_id),
                resistance=resistance_by_ticker.get(cycle.underlying),
                calculated_at=cc_exit_calculated_at,
                cc_exit_fees=cc_exit_fees,
            )
            | open_option_mark_status(cycle, option_marks, latest_session)
            for cycle in ordered_cycles
        ]

        # Each wheel's currently-committed capital as a share of the account:
        # of total account value when a Positions snapshot is on hand, otherwise
        # of the capital committed across every wheel right now.
        net_worth = getattr(self, "_net_worth", None) or {}
        account_total_value = net_worth.get("total_value") if net_worth.get("available") else None
        if account_total_value:
            denom, denom_label = account_total_value, "the total account value"
        else:
            denom = sum(w["capital_committed_now"] or 0.0 for w in wheels)
            denom_label = "the cash tied up across every wheel"
        for wheel in wheels:
            cap = wheel["capital_committed_now"] or 0.0
            wheel["capital_committed_pct"] = round(100.0 * cap / denom, 1) if denom and cap else None
            wheel["capital_committed_pct_of"] = denom_label

        # Any cycle with at least one long (LC/LP) leg additionally gets the
        # card payload built in _build_directional_card -- a lone
        # directional cycle, or an ordinary wheel that also bought a
        # protective put/call alongside its CSPs/covered calls. None when
        # there is no long leg at all (a plain wheel, or a buy-and-hold);
        # the existing wheel-card fields above are never touched by this.
        for wheel, cycle in zip(wheels, ordered_cycles):
            wheel["directional"] = _build_directional_card(
                cycle,
                through,
                today=date.today(),
                current_price=current_prices.get(cycle.underlying),
                option_mark_prices=option_mark_prices,
                chain_quotes=chain_quotes,
                account_total_value=account_total_value,
            )

        return {"wheels": wheels, "warnings": warnings}

    def _build_open_hedges(self, current_prices: dict[str, float | None]) -> list[dict[str, Any]]:
        """Every open, unpaired long option leg across ``all_cycles`` -- a
        protective put/call (or a lone directional long) still on the books.

        Filter-independent, like the Trade Log: a hedge needs managing whatever
        date window is on screen. A leg paired into a same-day ``Spread`` is
        excluded -- its risk is already defined, there is nothing to "wind down."
        Two or more open legs on the very same contract (same right, strike,
        expiry) within a cycle are merged into one entry first, via
        ``_merge_same_contract_legs`` -- e.g. a hedge built up across separate
        buys -- so the banner doesn't show the same hedge twice. Sorted
        soonest-expiry first, so the most urgent row leads the banner.
        """
        through = self.last_date or date.today()
        dividends = dividends_by_cycle(
            self.all_cycles, self.transactions, self._dividend_history(), self._untracked_shares_by_cycle()
        )
        hedges: list[dict[str, Any]] = []
        for cycle in self.all_cycles:
            spread_leg_ids: set[str] = set()
            for spread in cycle.spreads:
                spread_leg_ids.add(spread.short_leg_id)
                spread_leg_ids.add(spread.long_leg_id)
            groups: dict[tuple[str, float, date], list[OptionLeg]] = {}
            order: list[tuple[str, float, date]] = []
            for leg in cycle.legs:
                if not leg.is_open or leg.side != LONG or leg.expiry is None:
                    continue
                if leg.leg_id in spread_leg_ids:
                    continue
                key = (leg.right, leg.strike, leg.expiry)
                if key not in groups:
                    groups[key] = []
                    order.append(key)
                groups[key].append(leg)
            for key in order:
                hedges.append(
                    _open_hedge_entry(
                        cycle,
                        _merge_same_contract_legs(groups[key]),
                        through,
                        today=date.today(),
                        name=self._company_names.get(cycle.underlying),
                        current_price=current_prices.get(cycle.underlying),
                        dividends=dividends.get(cycle.cycle_id, 0.0),
                        metrics_cache=self._cycle_metrics_cache,
                    )
                )
        hedges.sort(key=lambda h: h["days_to_expiry"])
        return hedges

    def _build_open_positions(
        self,
        current_prices: dict[str, float | None],
        prev_closes: dict[str, float | None],
        wheels: Sequence[dict[str, Any]] = (),
    ) -> list[dict[str, Any]]:
        """One row per open option leg across ``all_cycles`` -- every covered
        call and cash-secured put still on the books, plus every open long put /
        call (a protective hedge or a directional punt). Buy-and-hold share lots
        are left out; the long legs are the same ones the hedge banner reasons
        about, shown here as compact data rows with an amber row background
        marking that their premium was *paid*, not received.

        ``wheels`` is the already-built Trade Log's ``wheels`` list; each row picks
        its cycle's campaign break-even price out of it rather than recomputing.

        Filter-independent, same reasoning as the Trade Log and hedge banner: an
        open contract needs watching whatever date window is on screen. Sorted by
        underlying then expiry so a symbol's rows sit together and read
        soonest-first within the group.
        """
        through = self.last_date or date.today()
        wheel_breakeven = {w["cycle_id"]: w.get("wheel_breakeven_price") for w in wheels}
        wheel_target = {w["cycle_id"]: w for w in wheels}
        rows: list[dict[str, Any]] = []
        for cycle in self.all_cycles:
            # The Trade Log's own figure, so the two can't disagree: the
            # known-basis lots, plus any untracked shares at the broker's
            # average cost (see _trade_log_entry).
            cost_basis = wheel_target.get(cycle.cycle_id, {}).get("cost_basis_per_share")
            for leg in cycle.legs:
                if not leg.is_open or leg.expiry is None:
                    continue
                short_wheel_leg = leg.side == SHORT and leg.strategy in (CSP, COVERED_CALL)
                if not (short_wheel_leg or leg.side == LONG):
                    continue
                rows.append(
                    _open_position_row(
                        cycle,
                        leg,
                        through,
                        today=date.today(),
                        name=self._company_names.get(cycle.underlying),
                        last_close=current_prices.get(cycle.underlying),
                        prev_close=prev_closes.get(cycle.underlying),
                        cost_basis=cost_basis,
                        wheel_breakeven=wheel_breakeven.get(cycle.cycle_id),
                        wheel_phase=wheel_target.get(cycle.cycle_id, {}).get("wheel_phase"),
                        profit_target_fields=_profit_target_fields(wheel_target.get(cycle.cycle_id)),
                        cc_exit_fields=_cc_exit_fields(wheel_target.get(cycle.cycle_id)),
                    )
                )
        rows = _merge_same_contract_rows(rows)
        # Real calendar today, deliberately not `through` (self.last_date --
        # a stale account's own last export date, which would otherwise give
        # each account in a Combined view a different "next Friday").
        today = date.today()
        roll_tickers = sorted({row["underlying"] for row in rows if row.get("type") in ("CC", "CSP")})
        expirations_by_ticker = self._option_expirations(roll_tickers)
        for row in rows:
            row["btc_targets"] = _btc_targets(row)
            if row.get("type") in ("CC", "CSP"):
                own_expiry = date.fromisoformat(row["expiration"]) if row.get("expiration") else None
                roll_target_date = _roll_target_date(
                    row["underlying"], today, own_expiry, expirations_by_ticker
                )
                if roll_target_date is None:
                    # This ticker has never been fetched successfully at
                    # all -- show unknown rather than guess weekly and risk
                    # being wrong for an actually-monthly-only name.
                    row["roll_dte"] = None
                    row["roll_target_date"] = None
                    row["min_roll_premium"] = None
                else:
                    roll_dte = (roll_target_date - today).days
                    row["roll_dte"] = roll_dte
                    row["roll_target_date"] = _iso(roll_target_date)
                    row["min_roll_premium"] = _min_roll_premium(row.get("strike"), roll_dte)
            else:
                row["roll_dte"] = None
                row["roll_target_date"] = None
                row["min_roll_premium"] = None
        rows.sort(key=lambda r: (r["underlying"], r["expiration"] or "", r["strike"] or 0.0))
        return rows

    def _build_earnings_in_view(
        self,
        open_positions: Sequence[dict[str, Any]],
        wheels: Sequence[dict[str, Any]],
        today: date,
    ) -> dict[str, Any]:
        """Next earnings date for every ticker that currently has an open option
        leg or held shares, plus a short "reports within 7 days" list for the
        Planner header.

        The dates come straight from :meth:`_fundamentals` (the same Yahoo fetch
        + ``data/earnings.json`` override the CC-/CSP-candidate tables already
        use -- no extra network call). ``before_expiry`` is the wheel-relevant
        bit: a report that lands on or before an open leg's expiry is a gap-risk
        the position can't dodge, so the expiration calendar flags that week and
        the workflow "Evaluate" bucket keys off it.
        """
        legs_by_ticker: dict[str, list[str]] = {}
        for row in open_positions:
            if row.get("expiration"):
                legs_by_ticker.setdefault(row["underlying"], []).append(row["expiration"])
        held = {w["underlying"] for w in wheels if (w.get("shares_held") or 0.0) > 1e-9}
        tickers = sorted(set(legs_by_ticker) | held)
        if not tickers:
            return {"tickers": [], "within_7d": []}

        fundamentals = self._fundamentals(tickers)
        out: list[dict[str, Any]] = []
        for ticker in tickers:
            earn = (fundamentals.get(ticker) or {}).get("earnings_date")
            if not earn:
                continue
            days = (earn - today).days
            if days < 0:
                continue  # a stale date the fetch hasn't refreshed yet
            expiries = sorted(legs_by_ticker.get(ticker, []))
            before_expiry = any(earn.isoformat() <= exp for exp in expiries)
            out.append(
                {
                    "ticker": ticker,
                    "earnings_date": earn.isoformat(),
                    "days_to_earnings": days,
                    "before_expiry": before_expiry,
                    "soonest_leg_expiry": expiries[0] if expiries else None,
                }
            )
        out.sort(key=lambda r: r["days_to_earnings"])
        return {
            "tickers": out,
            "within_7d": [r["ticker"] for r in out if r["days_to_earnings"] <= 7],
        }

    def _real_share_quantities(self) -> dict[str, float]:
        """Each ticker's real total share count as of the latest ledger row:
        the latest Portfolio Positions snapshot's count -- the broker's own,
        unfiltered by how much of it the wheel/cycle model can trace to a
        known lot -- rolled forward by every share-moving ledger row the
        snapshot predates (a buy, sale, assignment/call-away settlement or
        dividend reinvestment downloaded after the Positions file). Shared
        by `_build_cc_candidates` below (a covered call can be written
        against shares with no known cost basis just as well as ones with
        one -- the broker doesn't check) and by the Open option positions /
        Trade Log `shares_untracked` enrichment (build()); `{}` when there's
        no Positions snapshot to read at all.
        """
        if not (getattr(self, "_net_worth", None) or {}).get("available"):
            return {}
        totals: dict[str, float] = {}
        for row in self._net_worth.get("positions", []):
            if row.get("kind") == EQUITY and row.get("symbol"):
                totals[row["symbol"]] = totals.get(row["symbol"], 0.0) + (row.get("quantity") or 0.0)
        snapshot_day = datetime.fromisoformat(self._net_worth["as_of"]).date()
        for transaction in self.transactions:
            # Every non-option row's Quantity is its signed share change (0 on
            # a plain dividend or fee), so no action whitelist is needed: a
            # reinvestment or share transfer moves the count just like a buy.
            if transaction.is_option or not transaction.contracts or not transaction.underlying:
                continue
            if _not_yet_in_snapshot(transaction, snapshot_day):
                totals[transaction.underlying] = totals.get(transaction.underlying, 0.0) + transaction.contracts
        return totals

    def _broker_share_costs_by_symbol(self) -> dict[str, tuple[float, float, float]]:
        """``{ticker: (cost basis total, costed shares, uncosted shares)}``
        over every equity row the latest Positions snapshot reports for that
        ticker (e.g. separate Cash and Margin lots). A row with no cost basis
        (Fidelity shows "--" for shares just bought or assigned, until they
        settle) adds to the uncosted count. A ticker with a zero or short
        row is left out entirely: there's no average to take over it.
        """
        if not self._net_worth.get("available"):
            return {}
        totals: dict[str, tuple[float, float, float]] = {}
        unusable: set[str] = set()
        for row in self._net_worth.get("positions", []):
            symbol = row.get("symbol")
            if row.get("kind") != EQUITY or not symbol:
                continue
            quantity = row.get("quantity") or 0.0
            if quantity <= 0:
                unusable.add(symbol)
                continue
            cost, costed, uncosted = totals.get(symbol, (0.0, 0.0, 0.0))
            if row.get("cost_basis_total") is None:
                totals[symbol] = (cost, costed, uncosted + quantity)
            else:
                totals[symbol] = (cost + row["cost_basis_total"], costed + quantity, uncosted)
        return {symbol: costs for symbol, costs in totals.items() if symbol not in unusable}

    @staticmethod
    def _untracked_cost_per_share(
        cycle: Cycle, broker_share_costs: dict[str, tuple[float, float, float]]
    ) -> float | None:
        """The broker's average cost per share for ``cycle``'s ticker, the
        only cost on file for shares bought before the oldest loaded export.
        Averaged over the rows that carry a cost. Rows without one are
        accepted only when every such share is one this wheel's own lots
        already trace (e.g. the IRA's JXN: 300 old shares at $58.12 plus
        100 just assigned at $135, which the broker still shows as "--");
        those are costed from the ledger, not from this average. Otherwise
        the uncosted shares could be the untracked ones, and averaging over
        just the rows that have a cost would misprice them, so ``None``.
        """
        costs = broker_share_costs.get(cycle.underlying)
        if costs is None:
            return None
        cost_total, costed_shares, uncosted_shares = costs
        if costed_shares <= 1e-9:
            return None
        tracked_shares = sum(lot.remaining for lot in cycle.share_lots if lot.remaining > 1e-9)
        if uncosted_shares > tracked_shares + 1e-6:
            return None
        return cost_total / costed_shares

    def _untracked_shares_by_cycle(self) -> dict[str, float]:
        """``{cycle_id: shares}`` -- real shares (``_real_share_quantities``)
        beyond what each wheel's own lots trace, e.g. JXN: 0 tracked, 300 real,
        all bought before the oldest loaded export. A wheel claims the gap only
        while it still holds tracked shares or isn't CLOSED: a ticker keeps at
        most one open cycle at a time, and a closed one has sold out in the
        model's own terms, so the same real shares can't land on two wheels.
        Never negative: a real count below the tracked one (a snapshot that
        disagrees with the ledger) is left to the reconciliation warnings, not
        netted off here.
        """
        real_qty_by_symbol = self._real_share_quantities()
        untracked: dict[str, float] = {}
        for cycle in self.all_cycles:
            tracked = sum(lot.remaining for lot in cycle.share_lots if lot.remaining > 1e-9)
            if tracked <= 1e-9 and cycle.status == CLOSED:
                continue
            real_qty = real_qty_by_symbol.get(cycle.underlying)
            if real_qty is not None and real_qty - tracked > 1e-6:
                untracked[cycle.cycle_id] = real_qty - tracked
        return untracked

    def _option_mark_prices(self) -> dict[str, float]:
        """``{occ_symbol: last price per share}`` used to mark every
        still-open option leg to market (``option_open_pl``, and through it
        ``mark_to_market_pl`` on every surface -- see ``_trade_log_entry`` /
        ``cycle_metrics`` / ``portfolio_metrics``).

        Two sources, both the contract's last traded price (the valuation the
        broker's own Positions file uses):

        * the latest Positions snapshot of each account, as of that file;
        * the live option chain (``_option_chains``) for every open leg whose
          expiration hasn't passed, as of each contract's own last trade.

        Per contract the newer price wins (``newest_option_marks``). The
        snapshot alone used to be the only source, so a leg opened after the
        newest Positions download had no mark and was valued as if it would
        expire worthless -- e.g. a covered call sold last week counted its
        whole premium as already earned. A leg neither source prices still
        falls back to that expiry valuation, flagged by
        ``option_open_pl_marked`` = False ("est." in the UI).
        """
        return {occ: price for occ, (price, _) in self._option_marks().items()}

    def _option_marks(self) -> dict[str, tuple[float, date | None]]:
        """``_option_mark_prices`` with each price's as-of date kept."""
        snapshot_marks = [
            (row.occ_symbol, row.last_price, snapshot.as_of.date() if snapshot.as_of else None)
            for snapshot in (latest_snapshot_per_account(self.snapshots).values() if self.snapshots else ())
            for row in snapshot.rows
            if row.kind == OPTION and row.occ_symbol and row.last_price is not None
        ]
        return newest_option_marks(snapshot_marks, self._live_option_last_prices())

    def _live_option_last_prices(self) -> list[tuple[str, float, date | None]]:
        """``(occ_symbol, last price, last trade date)`` off the live option
        chain for every still-open leg not yet past its expiration. A failed
        fetch, a strike missing from the chain, or a contract with no trade
        yields no entry (that leg keeps whatever the snapshot has), never an
        invented price; fetch failures join ``_price_warnings`` once each."""
        today = date.today()
        open_legs = [
            leg for cycle in self.all_cycles for leg in cycle.legs if leg.is_open and leg.expiry >= today
        ]
        if not open_legs:
            return []
        chains = self._option_chains({(leg.underlying, leg.expiry) for leg in open_legs})
        for _, warning in chains.values():
            if warning and warning not in self._price_warnings:
                self._price_warnings.append(warning)
        marks: list[tuple[str, float, date | None]] = []
        for leg in open_legs:
            snapshot, _ = chains.get((leg.underlying, leg.expiry), (None, None))
            contract = snapshot.contract(leg.strike, leg.right) if snapshot is not None else None
            if contract is None or contract.last_price is None:
                continue
            traded = contract.last_trade_date.date() if contract.last_trade_date else None
            marks.append((leg.occ_symbol, contract.last_price, traded))
        return marks

    def _option_chains(
        self, pairs: set[tuple[str, date]]
    ) -> dict[tuple[str, date], tuple[marketdata.OptionChainSnapshot | None, str | None]]:
        """``{(ticker, expiry): (chain, warning)}`` -- one Yahoo chain fetch per
        pair, run in parallel the same way ``_current_prices()`` fans out its
        daily-close misses, and cached per pair for ``_LIVE_PRICE_TTL_SECONDS``
        so a quote is never refetched more often than the live stock price.
        A failed fetch comes back as ``(None, warning)``; callers treat that as
        unavailable and never substitute a stale or invented value. Shared by
        the directional card, CC TO EXIT and CSP TO ENTER, so the same pair is
        fetched once -- and process-wide (``_OPTION_CHAIN_CACHE``), so every
        account's Dashboard in a Combined build reads the same snapshot
        instead of refetching it once per account.
        """
        now = time.monotonic()
        cache = getattr(self, "_option_chain_cache", None)
        if cache is None:
            cache = self._option_chain_cache = _OPTION_CHAIN_CACHE
        if not hasattr(self, "_option_chain_fetched_at"):
            self._option_chain_fetched_at: dict[tuple[str, date], datetime] = {}
        with _OPTION_CHAIN_CACHE_LOCK:
            if cache is _OPTION_CHAIN_CACHE:
                _OPTION_CHAIN_DEMAND.update(pairs)
            stale = sorted(
                pair for pair in pairs if pair not in cache or now - cache[pair][0] >= _LIVE_PRICE_TTL_SECONDS
            )

        if stale:
            with ThreadPoolExecutor(max_workers=min(8, len(stale))) as pool:
                fetched = list(pool.map(_fetch_option_chain, stale))
            fetched_at = datetime.now(timezone.utc)
            with _OPTION_CHAIN_CACHE_LOCK:
                for pair, snapshot, warning in fetched:
                    cache[pair] = (now, snapshot, warning, fetched_at)
        with _OPTION_CHAIN_CACHE_LOCK:
            # Sorted: `pairs` is a set, and its order would leak into the warnings list.
            entries = {pair: cache[pair] for pair in sorted(pairs)}
        for pair, entry in entries.items():
            self._option_chain_fetched_at[pair] = entry[3]
        return {pair: (entry[1], entry[2]) for pair, entry in entries.items()}

    def _directional_chain_quotes(self) -> dict[tuple[str, date, float, str], marketdata.OptionContractQuote]:
        """Live bid/ask/implied-volatility for every still-open long leg --
        a lone directional cycle's own legs, and any long hedge leg sitting
        inside an otherwise-ordinary wheel cycle (e.g. a protective put
        alongside covered calls) -- keyed by ``(underlying, expiry, strike,
        right)``, the input ``wheel.optionsmath`` needs to derive delta/
        gamma/theta/vega for the directional card (see
        ``_build_directional_card``, which attaches to *any* cycle that has
        at least one long leg, not only a ``kind == "directional"`` one).
        A pair whose fetch fails, or whose response has no matching strike,
        simply has no entry here; callers read a missing key as
        "unavailable," never substitute a stale or invented value.
        """
        pairs: set[tuple[str, date]] = {
            (cycle.underlying, leg.expiry)
            for cycle in self.all_cycles
            for leg in cycle.legs
            if leg.is_open and leg.side == LONG
        }
        quotes: dict[tuple[str, date, float, str], marketdata.OptionContractQuote] = {}
        warnings: list[str] = []
        for (ticker, expiry), (snapshot, warning) in sorted(self._option_chains(pairs).items()):
            if snapshot is None:
                warnings.append(warning)
                continue
            for contract in snapshot.contracts:
                quotes[(ticker, expiry, contract.strike, contract.right)] = contract
        self._chain_quote_warnings = warnings
        return quotes

    def _cc_exit_fee_model(self) -> ccexit.FeeModel:
        """The fees CC TO EXIT charges a new covered call, measured from this
        account's own ledger (the broker's Commission + Fees columns):

        - Per contract to sell the call: the contract-weighted average over
          every call this account has sold to open. Fidelity's $0.65
          commission only when there is none to measure.
        - On the stock sale if assigned: fees / proceeds on the account's
          most recent stock sale date. Fidelity passes on the SEC's
          per-dollar fee on sales, and that rate changes over time, so the
          latest sale is the one that reflects today's rate.
          ``ccexit.SALE_FEE_RATE_FALLBACK`` only when the account has never
          sold stock.
        """
        call_contracts = call_fees = 0.0
        sales_by_day: dict[date, list[float]] = {}
        for t in self.transactions:
            if t.action == STO and t.right == "C" and t.contracts:
                call_contracts += abs(t.contracts)
                call_fees += t.total_fees
            elif t.action == SELL_STOCK and t.contracts and t.price:
                proceeds = abs(t.contracts) * t.price
                day = sales_by_day.setdefault(t.event_date, [0.0, 0.0])
                day[0] += t.total_fees
                day[1] += proceeds
        option_fee, option_source = ccexit.OPTION_FEE_PER_CONTRACT, "Fidelity's $0.65 commission; no call sales to measure"
        if call_contracts > 0:
            option_fee = call_fees / call_contracts
            option_source = f"your average over {call_contracts:,.0f} call contracts sold"
        sale_rate, sale_source = ccexit.SALE_FEE_RATE_FALLBACK, ccexit.SALE_FEE_FALLBACK_SOURCE
        if sales_by_day:
            latest = max(sales_by_day)
            fees_paid, proceeds = sales_by_day[latest]
            if proceeds > 0:
                sale_rate = fees_paid / proceeds
                when = latest.strftime("%b %d, %Y").replace(" 0", " ")
                # A measured $0 is real data, but say so: it most likely means
                # the broker showed no fee on that sale, not that none applies.
                sale_source = (
                    f"the rate on your latest stock sale, {when}"
                    if fees_paid > 0
                    else f"your latest stock sale, {when}, showed no fee, so none is counted"
                )
        return ccexit.FeeModel(option_fee, option_source, sale_rate, sale_source)

    def _cc_exit_chains(
        self,
        current_prices: dict[str, float | None],
        untracked_by_cycle: dict[str, float],
    ) -> dict[str, ccexit.ExitChain]:
        """``{cycle_id: ExitChain}`` for every wheel with at least one call's
        worth (100) of uncovered shares and a live price -- the only wheels
        CC TO EXIT needs option prices for. One expiration per ticker
        (``ccexit.pick_expiration``), counted from the real calendar today,
        not the last export date. A ticker with no listed expirations or a
        failed chain fetch still gets an entry, with the reason, so the
        result says why instead of going quiet. Each entry also carries the
        ticker's historical resistance zones (``pricezones``, from the same
        daily-history cache CSP TO ENTER's support reads), context for the
        strike CC TO EXIT picks, never an input to the pick.
        """
        today = date.today()
        needs: dict[str, str] = {}  # cycle_id -> ticker
        for cycle in self.all_cycles:
            held = sum(lot.remaining for lot in cycle.share_lots if lot.remaining > 1e-9)
            held += untracked_by_cycle.get(cycle.cycle_id, 0.0)
            uncovered = held - _open_covered_call_shares(cycle)
            if uncovered >= OPTION_MULTIPLIER - 1e-6 and current_prices.get(cycle.underlying) is not None:
                needs[cycle.cycle_id] = cycle.underlying
        if not needs:
            return {}

        expirations = self._option_expirations(sorted(set(needs.values())))
        expiry_of = {ticker: ccexit.pick_expiration(expirations.get(ticker, []), today) for ticker in set(needs.values())}
        chains = self._option_chains({(t, e) for t, e in expiry_of.items() if e is not None})
        for snapshot, warning in chains.values():
            if warning:
                self._price_warnings.append(warning)
        bars = self._daily_bars(sorted(set(needs.values())))
        resistance = {
            ticker: pricezones.analyze(bars.get(ticker, []), pricezones.RESISTANCE) for ticker in set(needs.values())
        }

        out: dict[str, ccexit.ExitChain] = {}
        for cycle_id, ticker in needs.items():
            expiry = expiry_of[ticker]
            if expiry is None:
                out[cycle_id] = ccexit.ExitChain(
                    today, None, None, f"No upcoming option expirations for {ticker} could be loaded.",
                    resistance=resistance[ticker],
                )
                continue
            snapshot, _ = chains[(ticker, expiry)]
            if snapshot is None:
                out[cycle_id] = ccexit.ExitChain(
                    today, expiry, None, f"Option prices for {ticker} {expiry.isoformat()} couldn't be loaded.",
                    resistance=resistance[ticker],
                )
                continue
            calls = tuple(
                ccexit.CallQuote(c.strike, c.bid, c.ask, c.implied_volatility)
                for c in snapshot.contracts
                if c.right == "C"
            )
            out[cycle_id] = ccexit.ExitChain(
                today,
                expiry,
                calls,
                quotes_as_of=snapshot.options_as_of,
                fetched_at=self._option_chain_fetched_at.get((ticker, expiry)),
                resistance=resistance[ticker],
            )
        return out

    def _profit_target_resistance(
        self, untracked_by_cycle: dict[str, float]
    ) -> dict[str, profittarget.Resistance]:
        """``{ticker: Resistance}`` for every ticker with shares held, calls
        written or not: Profit Target covers the whole position, unlike CC TO
        EXIT, which only looks at tickers with uncovered shares."""
        held = {
            cycle.underlying
            for cycle in self.all_cycles
            if sum(lot.remaining for lot in cycle.share_lots) + untracked_by_cycle.get(cycle.cycle_id, 0.0) > 1e-9
            and cycle.underlying not in marketdata.STABLE_NAV_FUNDS
        }
        if not held:
            return {}
        bars = self._daily_bars(sorted(held))
        today = date.today()
        return {ticker: profittarget.nearest_resistance(bars.get(ticker, []), today) for ticker in held}

    def _daily_bars(self, tickers: Sequence[str]) -> dict[str, list[marketdata.PricePoint]]:
        """Daily OHLCV history per ticker -- the same cache/memo first, then
        thread-pool fetch ``_price_stats`` documents, but asking for daily
        high/low (``require_ranges``) so a close-only cache is refetched once.
        Fetch warnings append to ``self._price_warnings``."""
        out: dict[str, list[marketdata.PricePoint]] = {}
        misses: list[str] = []
        for ticker in tickers:
            local = marketdata.get_price_series(ticker, local_only=True, require_ranges=True)
            if local is None:
                misses.append(ticker)
                continue
            points, warns = local
            self._price_warnings.extend(w for w in warns if w not in self._price_warnings)
            out[ticker] = points
        if misses:
            with ThreadPoolExecutor(max_workers=min(8, len(misses))) as pool:
                fetched = pool.map(lambda t: marketdata.get_price_series(t, require_ranges=True), misses)
                for ticker, (points, warns) in zip(misses, fetched):
                    self._price_warnings.extend(w for w in warns if w not in self._price_warnings)
                    out[ticker] = points
        return out

    def _build_support_risk(self, prices: dict[str, float | None]) -> dict[str, dict[str, Any]]:
        """``{TICKER: payload}``: the support holding-risk warning for every
        ticker with a last price (``wheel/supportrisk.py``), from the same
        daily history the CSP TO ENTER support reads. Never raises: a ticker
        without enough history simply carries no warning."""
        priced = sorted(t for t, price in prices.items() if t and price is not None and price > 0)
        if not priced:
            return {}
        today = date.today()
        bars = self._daily_bars(priced)
        return {
            ticker: supportrisk.support_risk_payload(
                supportrisk.calculate_support_risk(bars.get(ticker, []), today)
            )
            for ticker in priced
        }

    def _build_csp_to_enter(self, prices: dict[str, float | None]) -> dict[str, dict[str, Any]]:
        """``{TICKER: payload}``: the canonical CSP TO ENTER for each ticker
        (``wheel/cspentry.py``), from its daily history, ``prices[ticker]``
        and the put side of one expiration's chain. The expiration is CSP TO
        ENTER's own pick (``cspentry.pick_expiration``), independent of CC TO
        EXIT's; the chain comes from the shared, process-wide
        ``_option_chains`` cache, so when both pick the same date a ticker
        needing both still costs one fetch. A ticker whose history shows no
        relevant support skips the chain fetch entirely: no put could
        qualify. Missing data never raises; it comes back as NO QUALIFYING
        CSP with the reason. Every result carries the chain's quote and
        fetch time and this build's one calculation time.
        """
        tickers = sorted(t for t in prices if t)
        if not tickers:
            return {}
        today = date.today()
        calculated_at = datetime.now(timezone.utc)
        priced = [t for t in tickers if prices[t] is not None and prices[t] > 0]
        bars = self._daily_bars(priced)
        support = {t: cspentry.analyze_support(bars.get(t, [])) for t in priced}
        needs_chain = sorted(
            t for t in priced if cspentry.select_support_zone(support[t], prices[t])[0] is not None
        )
        expirations = self._option_expirations(needs_chain) if needs_chain else {}
        expiry_of = {t: cspentry.pick_expiration(expirations.get(t, []), today) for t in needs_chain}
        chains = self._option_chains({(t, e) for t, e in expiry_of.items() if e is not None})
        for _, warning in chains.values():
            if warning and warning not in self._price_warnings:
                self._price_warnings.append(warning)

        out: dict[str, dict[str, Any]] = {}
        for ticker in tickers:
            if ticker not in support:
                result = cspentry.calculate_csp_to_enter(
                    current_price=prices[ticker], bars=[], expiry=None, today=today, puts=None,
                    calculated_at=calculated_at,
                )
                out[ticker] = _csp_to_enter_payload(result, ticker)
                continue
            expiry = expiry_of.get(ticker)
            puts: tuple[cspentry.PutQuote, ...] | None = None
            unavailable = None
            quotes_as_of = None
            if ticker in expiry_of:
                snapshot = chains[(ticker, expiry)][0] if expiry is not None else None
                if expiry is None:
                    unavailable = f"No upcoming option expirations for {ticker} could be loaded."
                elif snapshot is None:
                    unavailable = f"Option prices for {ticker} {expiry.isoformat()} couldn't be loaded."
                else:
                    puts = tuple(
                        cspentry.PutQuote(
                            c.strike, c.bid, c.ask, c.implied_volatility, c.open_interest, c.volume
                        )
                        for c in snapshot.contracts
                        if c.right == "P"
                    )
                    quotes_as_of = snapshot.options_as_of
            result = cspentry.recommend_put(
                current_price=prices[ticker],
                support=support[ticker],
                expiry=expiry,
                today=today,
                puts=puts,
                chain_unavailable_reason=unavailable,
                risk_free_rate=DIRECTIONAL_RISK_FREE_RATE_ASSUMPTION,
                quotes_as_of=quotes_as_of,
                fetched_at=getattr(self, "_option_chain_fetched_at", {}).get((ticker, expiry)) if puts is not None else None,
                calculated_at=calculated_at,
            )
            out[ticker] = _csp_to_enter_payload(result, ticker)
        return out

    # ---- credit spreads ----

    def credit_spread_positions(
        self, account_id: str | None = None, account_label: str | None = None
    ) -> list[creditspreads.SpreadPosition]:
        """Every credit spread in this account's full ledger history (the
        engine's same-day pairs that took in a net credit), open and closed.
        Built from ``all_cycles``, never the date-filtered view, so an open
        spread always shows however the range is set."""
        legs = {leg.leg_id: leg for cycle in self.all_cycles for leg in cycle.legs}
        spreads = [spread for cycle in self.all_cycles for spread in cycle.spreads]
        return creditspreads.credit_spread_positions(
            spreads, legs, account_id=account_id, account_label=account_label
        )

    def account_equity(self) -> tuple[float | None, str]:
        """``(total account value, where it came from)`` for position sizing:
        the latest Positions export's total value, or ``None`` without one."""
        net_worth = self._net_worth
        if not net_worth.get("available") or not net_worth.get("total_value"):
            return None, "No Positions export loaded, so trades can't be sized to your account."
        return net_worth["total_value"], f"Total value in your Positions export of {net_worth['as_of'][:10]}"

    def build_credit_spreads(
        self,
        settings: creditspreads.SpreadSettings,
        *,
        filters: Filters | None = None,
        check: creditspreads.SpreadCheck | None = None,
        check_error: str | None = None,
        positions: list[creditspreads.SpreadPosition] | None = None,
        equity: tuple[float | None, str] | None = None,
        settings_warnings: Sequence[str] = (),
        today: date | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """The Credit Spreads tab's whole payload (``/api/spreads``): entry
        scan and recommendations for ``settings.underlyings``, guidance for
        every open spread, the hand-picked ``check``, and performance. Every
        number comes from ``wheel/creditspreads.py``. ``positions``/``equity``
        default to this account's own; the Combined view passes every
        account's. Chains come from the shared ``_option_chains`` cache in
        one parallel batch; a failed fetch becomes a stated reason, never a
        substituted price. Fetch warnings raised here are returned with this
        payload and removed from ``_price_warnings`` so they never leak into
        the Wheel dashboard's own warning list.
        """
        filters = filters or Filters()
        today = today or date.today()
        now = now or datetime.now(timezone.utc)
        warnings_before = len(self._price_warnings)
        positions = self.credit_spread_positions() if positions is None else positions
        account_equity, equity_source = self.account_equity() if equity is None else equity
        fee = ccexit.OPTION_FEE_PER_CONTRACT
        rate = DIRECTIONAL_RISK_FREE_RATE_ASSUMPTION

        tickers = list(settings.underlyings)
        if check is not None and check.ticker not in tickers:
            tickers.append(check.ticker)
        listed = self._option_expirations(tickers)
        scan_dates = {
            t: creditspreads.scan_expirations(listed.get(t, []), today, settings) for t in settings.underlyings
        }
        open_positions = [p for p in positions if not p.is_closed]
        pairs = {(t, d) for t, dates in scan_dates.items() for d in dates}
        pairs |= {(p.ticker, p.expiry) for p in open_positions if p.expiry >= today}
        if check is not None:
            pairs.add((check.ticker, check.expiry))
        fetched = self._option_chains(pairs) if pairs else {}
        fetched_at = getattr(self, "_option_chain_fetched_at", {})
        chains: dict[tuple[str, date], creditspreads.ChainQuotes] = {}
        chain_errors: dict[tuple[str, date], str] = {}
        for pair, (snapshot, warning) in fetched.items():
            if snapshot is None:
                chain_errors[pair] = f"Option prices for {pair[0]} {pair[1].isoformat()} couldn't be loaded."
                if warning:
                    self._price_warnings.append(warning)
            else:
                chains[pair] = _chain_quotes(snapshot, fetched_at.get(pair))

        bars = self._daily_bars(tickers)
        fundamentals = self._fundamentals(tickers)
        contexts = {
            t: creditspreads.market_context(
                t,
                [b.close for b in bars.get(t, [])],
                (fundamentals.get(t) or {}).get("earnings_date"),
                today=today,
            )
            for t in tickers
        }

        open_count = sum(1 for p in open_positions if p.contracts_open > 1e-9)
        scan_rows: list[dict[str, Any]] = []
        recommendations: list[dict[str, Any]] = []
        for ticker in settings.underlyings:
            dates = scan_dates[ticker]
            candidates: list[creditspreads.SpreadCandidate] = []
            notes: list[str] = []
            for expiry in dates:
                chain = chains.get((ticker, expiry))
                if chain is None:
                    notes.append(chain_errors.get((ticker, expiry), f"No option prices for {expiry.isoformat()}."))
                    continue
                found, skipped = creditspreads.scan_chain(
                    chain=chain,
                    today=today,
                    settings=settings,
                    context=contexts[ticker],
                    account_equity=account_equity,
                    risk_free_rate=rate,
                    fee_per_contract=fee,
                )
                candidates.extend(found)
                notes.extend(skipped)
            loaded = [chains[(ticker, d)] for d in dates if (ticker, d) in chains]
            unavailable = None
            if not dates:
                unavailable = (
                    f"No listed {ticker} expiration between {settings.entry_dte_min} and "
                    f"{settings.entry_dte_max} DTE could be loaded."
                )
            elif not loaded:
                unavailable = f"Option prices for {ticker} couldn't be loaded."
            candidates.sort(key=lambda c: (c.status != creditspreads.QUALIFIES, c.rank_key))
            scan_rows.append(
                {
                    "ticker": ticker,
                    "spot": loaded[0].spot if loaded else None,
                    "quote": loaded[0].timing.payload(now) if loaded else None,
                    "context": contexts[ticker].payload(),
                    "expirations": [d.isoformat() for d in dates],
                    "candidates": [creditspreads.candidate_payload(c, now) for c in candidates],
                    "notes": notes,
                    "unavailable_reason": unavailable,
                }
            )
            recommendation = creditspreads.recommend(
                ticker,
                candidates,
                open_spread_count=open_count,
                settings=settings,
                now=now,
                unavailable_reason=unavailable,
            )
            recommendations.append(creditspreads.recommendation_payload(recommendation, now))

        guidance: dict[str, creditspreads.Guidance] = {}
        for position in open_positions:
            pair = (position.ticker, position.expiry)
            guidance[position.spread_id] = creditspreads.manage_spread(
                position,
                today=today,
                chain=chains.get(pair),
                settings=settings,
                risk_free_rate=rate,
                now=now,
                chain_unavailable_reason=chain_errors.get(pair),
            )
        open_rows = sorted(
            (creditspreads.guidance_payload(g, settings, now) for g in guidance.values()),
            key=lambda row: (row["expiry"], row["ticker"], row["short_strike"]),
        )
        # Same date rule as the performance figures (close date in range), so
        # the table always lists exactly the spreads the tiles count. Open
        # spreads are current positions and show regardless of the range.
        closed_rows = sorted(
            (
                creditspreads.position_payload(p, settings)
                for p in creditspreads.closed_in_range(positions, filters.start, filters.end)
            ),
            key=lambda row: (row["close_date"] or "", row["ticker"]),
            reverse=True,
        )

        check_payload: dict[str, Any] | None = {"error": check_error} if check_error else None
        if check is not None:
            chain = chains.get((check.ticker, check.expiry))
            listed_dates = listed.get(check.ticker, [])
            if chain is None:
                reason = chain_errors.get((check.ticker, check.expiry)) or "No option prices for that date."
                if listed_dates and check.expiry not in listed_dates:
                    reason = f"{check.expiry.isoformat()} is not a listed {check.ticker} expiration."
                check_payload = {"error": reason}
            else:
                try:
                    candidate = creditspreads.evaluate_spread(
                        ticker=check.ticker,
                        strategy=check.strategy,
                        chain=chain,
                        short_strike=check.short_strike,
                        long_strike=check.long_strike,
                        today=today,
                        settings=settings,
                        context=contexts[check.ticker],
                        account_equity=account_equity,
                        risk_free_rate=rate,
                        fee_per_contract=fee,
                    )
                except ValueError as error:
                    check_payload = {"error": str(error)}
                else:
                    check_payload = {
                        "candidate": creditspreads.candidate_payload(candidate, now),
                        "risks": creditspreads.candidate_risks(candidate, now),
                    }

        warnings = list(dict.fromkeys(self._price_warnings[warnings_before:]))
        del self._price_warnings[warnings_before:]
        return {
            "api_version": creditspreads.API_VERSION,
            "settings": settings.as_dict(),
            "settings_warnings": list(settings_warnings),
            "calculated_at": now.isoformat(),
            "today": today.isoformat(),
            "account_equity": {"value": account_equity, "source": equity_source},
            "fee_per_contract": fee,
            "risk_free_rate": rate,
            "open_spread_count": open_count,
            "scan": scan_rows,
            "recommendations": recommendations,
            "check": check_payload,
            "check_expirations": {
                t: [d.isoformat() for d in listed.get(t, []) if 0 < (d - today).days <= 120] for t in tickers
            },
            "open_spreads": open_rows,
            "closed_spreads": closed_rows,
            "performance": creditspreads.performance(
                positions, guidance, settings, start=filters.start, end=filters.end
            ),
            "notes": [creditspreads.OVERLAP_NOTE, creditspreads.PAIRING_NOTE],
            "warnings": warnings,
        }

    def _build_cc_candidates(self, wheels: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        """Every position holding shares not yet covered by an open covered
        call. Positions with >= 100 uncovered shares are the actionable ones
        -- a covered call could be written -- and carry a (negative)
        ``contracts_available``; positions under 100 are still listed for
        visibility, with it ``None``. Built entirely from the already-
        assembled Trade Log ``wheels``; filter-independent like them.

        Share counts (held, covered, uncovered) and the CC TO EXIT fields
        are the wheel's own ``cc_to_exit_detail`` / ``cc_to_exit*`` -- the
        one CC TO EXIT calculation (``wheel/ccexit.py``), so this table can
        never disagree with any other. Held counts every real share, the
        broker's untracked ones included: writing a call needs real shares in
        the account, not a provable cost basis on them.

        ``unrealized_pl`` / ``unrealized_pl_pct`` are the shares' total gain or
        loss against their raw average cost basis (premium already banked is
        deliberately *not* netted in), marked to the last close. ``sector``
        comes from ``wheel.reference``; ``earnings_date`` / ``days_to_earnings``
        from :meth:`_fundamentals` (Yahoo, cached, hand-file override).
        """
        # Same "tracked + untracked" share count the row loop below uses, just
        # ahead of time -- a wheel with 0 tracked shares but a real position
        # (JXN) still needs its sector/earnings prefetched.
        fundamentals = self._fundamentals(
            [
                w["underlying"]
                for w in wheels
                if (w.get("shares_held") or 0.0) + (w.get("shares_untracked") or 0.0) > 1e-9
            ]
        )
        today = date.today()
        rows: list[dict[str, Any]] = []
        for wheel in wheels:
            tracked_shares = wheel.get("shares_held") or 0.0
            untracked_shares = wheel.get("shares_untracked") or 0.0
            # Every share really held (tracked + the broker's untracked count,
            # see Dashboard._untracked_shares_by_cycle) and how many of them
            # open calls already cover, straight from CC TO EXIT's own result.
            detail = wheel.get("cc_to_exit_detail") or {}
            shares = detail.get("shares_held") or 0.0
            covered_shares = detail.get("covered_shares") or 0.0
            uncovered_shares = detail.get("uncovered_shares") or 0.0
            if uncovered_shares <= 1e-9:
                continue
            meets_threshold = uncovered_shares >= OPTION_MULTIPLIER - 1e-9
            cost_basis = wheel.get("cost_basis_per_share")
            last_close = wheel.get("current_price")
            # Total unrealized gain/loss on the shares with a cost on file vs.
            # their raw average cost basis (not a break-even -- premium already
            # banked is not netted in here), marked to the last close. Untracked
            # shares count once the broker file gives their cost
            # (`untracked_cost_per_share`, already blended into cost_basis);
            # without it there is nothing to measure them against.
            priced_shares = tracked_shares + (
                untracked_shares if wheel.get("untracked_cost_per_share") is not None else 0.0
            )
            has_marks = cost_basis is not None and last_close is not None
            gain = round(priced_shares * (last_close - cost_basis), 2) if has_marks else None
            gain_pct = (
                round(100.0 * (last_close - cost_basis) / cost_basis, 2)
                if has_marks and cost_basis
                else None
            )
            rows.append(
                {
                    "cycle_id": wheel["cycle_id"],
                    "underlying": wheel["underlying"],
                    "name": wheel.get("name"),
                    "is_wheel": bool(wheel.get("is_wheel")),
                    # Shown in the "Wheel" column; a plain buy-and-hold lot has none.
                    "wheel": wheel["cycle_id"] if wheel.get("is_wheel") else None,
                    "shares_held": round(shares, 4),
                    "shares_untracked": round(untracked_shares, 4) if untracked_shares > 1e-6 else None,
                    # Broker's average cost the untracked shares are priced at.
                    "untracked_cost_per_share": wheel.get("untracked_cost_per_share"),
                    # Already backing an open covered call; None when no call is open.
                    "shares_covered": round(covered_shares, 4) if covered_shares > 1e-6 else None,
                    "meets_threshold": meets_threshold,
                    # The covered-call position that could be opened, so it reads
                    # negative (a short call), e.g. 175 shares -> -1. None when
                    # there aren't 100 shares to cover a contract.
                    "contracts_available": (
                        -(int(uncovered_shares // OPTION_MULTIPLIER)) if meets_threshold else None
                    ),
                    "cost_basis_per_share": cost_basis,
                    "wheel_breakeven": wheel.get("wheel_breakeven_price"),
                    "last_close": last_close,
                    **_cc_exit_fields(wheel),
                    "unrealized_pl": gain,
                    "unrealized_pl_pct": gain_pct,
                    "sector": sector_of(wheel["underlying"]),
                    "earnings_date": (
                        earn.isoformat()
                        if (earn := (fundamentals.get(wheel["underlying"], {}) or {}).get("earnings_date"))
                        else None
                    ),
                    "days_to_earnings": (
                        (earn - today).days
                        if (earn := (fundamentals.get(wheel["underlying"], {}) or {}).get("earnings_date"))
                        else None
                    ),
                }
            )
        # Actionable positions first, then the sub-100 lots, each alphabetical.
        rows.sort(key=lambda r: (not r["meets_threshold"], r["underlying"]))
        return rows

    def _build_csp_candidates(
        self,
        wheels: Sequence[dict[str, Any]],
        exposure: dict[str, float],
    ) -> list[dict[str, Any]]:
        """Tickers this account has wheeled **profitably** in the past -- names
        worth a fresh cash-secured put -- one row per underlying, summed over
        every wheel on it, keeping only the net-positive ones. Each carries its
        latest close (so the frontend can size it against free cash) and a
        0-5 **``stars``** rating with a full ``star_breakdown`` -- see
        :func:`csp_star_score`. ``exposure`` is :func:`sector_exposure` for the
        book, feeding the diversification nudge.
        """
        winners = {t: a for t, a in aggregate_csp_history(wheels).items() if is_csp_history_winner(a)}
        fundamentals = self._fundamentals(sorted(winners))
        # Drop the outright-ineligible (non-common, LP in the name) before
        # paying for a price fetch; the price-band check waits for last close.
        winners = {
            t: a
            for t, a in winners.items()
            if _csp_ticker_verdict(t, self._company_names.get(t), None, fundamentals.get(t))[0] is None
        }
        stats = self._price_stats(sorted(winners))
        today = date.today()

        rows: list[dict[str, Any]] = []
        for ticker, agg in winners.items():
            fund = fundamentals.get(ticker) or {}
            stat = stats.get(ticker, {})
            reason, unvetted = _csp_ticker_verdict(ticker, self._company_names.get(ticker), stat.get("last"), fund)
            if reason:  # price now known: outside the $10-$350 band, or a known thin/small name
                continue
            sector = sector_of(ticker)
            earn = fund.get("earnings_date")
            facts = {
                "name": self._company_names.get(ticker),
                "last_close": _money(stat.get("last")),
                "sector": sector,
                "earnings_date": earn.isoformat() if earn else None,
                "days_to_earnings": (earn - today).days if earn else None,
                "vol_annual_pct": stat.get("vol_annual_pct"),
                "price_position": stat.get("price_position"),
                "vetting": _csp_vetting(unvetted, fund),
            }
            rows.append(csp_candidate_row(ticker, agg, facts, exposure.get(sector or "Unknown", 0.0), today))
        rows.sort(key=lambda r: (-r["star_breakdown"]["raw_stars"], -(r["net_realized_pl"] or 0.0)))
        return rows

    def _build_wheel_targets_banner(
        self, wheels: Sequence[dict[str, Any]], csp_to_enter: dict[str, dict[str, Any]] | None = None
    ) -> list[dict[str, Any]]:
        """Running wheels with a phase-specific target to aim for right now,
        for the Dashboard's price-target banner. ``profit_target`` and the
        ``cc_to_exit`` fields (plus their explanations) are already computed
        once, in ``_trade_log_entry``; CSP TO ENTER once per ticker, in
        ``csp_to_enter`` (``_build_csp_to_enter``) -- this just filters to
        open wheels with a known phase and sorts the wheel closest to its
        phase-appropriate target first (same "surface what needs attention"
        spirit as the open-hedge banner). ``gap_pct``: see
        ``wheel_target_gap_pct``.
        """
        rows: list[dict[str, Any]] = []
        for w in wheels:
            if not w.get("is_wheel") or not w.get("is_open") or w.get("wheel_phase") is None:
                continue
            last_close = w.get("current_price")
            gap_pct = wheel_target_gap_pct(w, (csp_to_enter or {}).get(w["underlying"]), last_close)
            rows.append(
                {
                    "cycle_id": w["cycle_id"],
                    "underlying": w["underlying"],
                    "name": w.get("name"),
                    "wheel_phase": w.get("wheel_phase"),
                    **_profit_target_fields(w),
                    **_cc_exit_fields(w),
                    "last_close": last_close,
                    "shares_held": w.get("shares_held"),
                    "shares_untracked": w.get("shares_untracked"),
                    "gap_pct": gap_pct,
                }
            )
        rows.sort(key=lambda r: (abs(r["gap_pct"]) if r["gap_pct"] is not None else float("inf"), r["underlying"]))
        return rows

    # ---- query ----

    def _refresh_price_marked(self) -> dict[str, float | None]:
        """Current live prices, with every filter-independent, price-marked
        cache (trade log, hedges, open positions, candidates, CSP TO ENTER)
        rebuilt if a newer price fetch landed since they were last built.
        Shared by :meth:`build` and :meth:`csp_candidate_inputs` so both read
        the same generation of marks."""
        current_prices = self._current_prices()
        if self._price_marked_at != self._price_cache_at:
            # A newer live-price fetch landed since these were last built (or
            # this is the first build ever) -- every mark below is stale, not
            # just whichever of these happens to still be None. Without this,
            # _current_prices() refreshing every _LIVE_PRICE_TTL_SECONDS did
            # nothing observable: these six are what the frontend actually
            # renders, and an `is None` guard alone means "built once, kept
            # forever" regardless of how often the live price underneath it
            # moves on.
            self._wheel_return = None
            self._trade_log = None
            self._open_hedges = None
            self._open_positions = None
            self._cc_candidates = None
            self._csp_candidates = None
            self._csp_to_enter = None
            self._support_risk = None
            self._cycle_metrics_cache = {}
        if self._wheel_return is None:
            index_prices, _, _ = self._live_quotes(BENCHMARK_TICKERS, time.monotonic())
            self._wheel_return = self._build_wheel_return(
                current_prices, option_mark_prices=self._option_mark_prices(), index_prices=index_prices
            )
        if self._trade_log is None:
            self._trade_log = self._build_trade_log(current_prices)
        if self._open_hedges is None:
            self._open_hedges = self._build_open_hedges(current_prices)
        if self._open_positions is None:
            self._open_positions = self._build_open_positions(
                current_prices, self._prev_closes, (self._trade_log or {}).get("wheels", [])
            )
        if self._cc_candidates is None:
            self._cc_candidates = self._build_cc_candidates((self._trade_log or {}).get("wheels", []))
        if self._csp_candidates is None:
            _wheels = (self._trade_log or {}).get("wheels", [])
            self._csp_candidates = self._build_csp_candidates(_wheels, sector_exposure(_wheels))
        if self._csp_to_enter is None:
            # Every ticker any surface shows CSP TO ENTER for: open positions /
            # wheels (the live marks) and the CSP candidates (their own last
            # price, same live-quote source). The live mark wins on overlap.
            entry_prices = {row["underlying"]: row.get("last_close") for row in self._csp_candidates or []}
            entry_prices.update(current_prices)
            self._csp_to_enter = self._build_csp_to_enter(entry_prices)
            self._support_risk = self._build_support_risk(entry_prices)
        self._price_marked_at = self._price_cache_at
        return current_prices

    def csp_candidate_inputs(self) -> dict[str, Any]:
        """The three filter-independent payload keys another account's
        single-account view merges into its CSP candidates
        (``AccountRegistry.build``), exactly as :meth:`build` would return
        them, without paying for the filtered P&L/capital work of a full
        build this account's own view doesn't need."""
        self._refresh_price_marked()
        return {
            "csp_candidates": self._csp_candidates,
            "csp_candidate_history": aggregate_csp_history((self._trade_log or {}).get("wheels", [])),
            "csp_to_enter": self._csp_to_enter or {},
            "support_risk": self._support_risk or {},
        }

    def _open_option_pl_by_book(self, cycles: Sequence[Cycle]) -> dict[str, float]:
        """Open option P/L split into the wheel / spread / hedge books, each
        leg marked exactly as ``option_open_pl`` marks it, so the books add
        up to the portfolio's open option P/L."""
        marks = self._option_mark_prices()
        totals = dict.fromkeys(OPTION_BOOK_NAMES, 0.0)
        for cycle in cycles:
            for book, figures in option_books(cycle, marks).items():
                totals[book] += figures["open_pl"]
        return totals

    def _pnl_history(
        self,
        cycles: Sequence[Cycle],
        transactions: Sequence[Transaction],
        through: date,
        filters: Filters,
        portfolio: PortfolioMetrics,
    ) -> dict[str, Any]:
        """The Cumulative Wheel P/L chart's realized and mark-to-market
        series (``wheel/pnlhistory.py``) for the same cycles, dividends and
        portfolio figures this build reports. Today's point is left off a
        view cropped to an end date before the account's last transaction:
        today's prices don't belong on a deliberately historical slice."""
        tickers = sorted(
            {lot.underlying for cycle in cycles for lot in cycle.share_lots if lot.basis_per_share is not None}
        )
        allocations = dividend_allocations_by_cycle(
            cycles, transactions, self._dividend_history(), self._untracked_shares_by_cycle()
        )
        historical_crop = filters.end is not None and self.last_date is not None and filters.end < self.last_date
        today = None
        if not historical_crop:
            today = pnlhistory.TodayValuation(
                valuation_date=date.today(),
                mark_to_market_pl=_money(portfolio.mark_to_market_pl),
                option_realized_pl=portfolio.option_realized_pl,
                stock_realized_pl=portfolio.stock_realized_pl,
                dividends_received=portfolio.dividends_received,
                stock_unrealized_pl=portfolio.stock_unrealized_pl,
                option_open_pl=portfolio.option_open_pl,
                option_open_pl_marked=portfolio.option_open_pl_marked,
                option_open_pl_by_book=self._open_option_pl_by_book(cycles),
            )
        return pnlhistory.pnl_history(
            cycles,
            self._daily_bars(tickers) if tickers else {},
            through,
            dividend_payments=[
                (allocation.row.event_date, allocation.amount)
                for cycle_allocations in allocations.values()
                for allocation in cycle_allocations
            ],
            today=today,
        )

    def build(self, filters: Filters | None = None) -> dict[str, Any]:
        filters = filters or Filters()
        transactions = [t for t in self.transactions if filters.matches_transaction(t)]

        if transactions:
            cycles, engine = build_cycles(transactions)
            through = filters.end or max(t.event_date for t in transactions)
        else:
            cycles, engine = [], WheelEngine([])
            through = filters.end or self.last_date or date.today()

        # Reconciliation is a claim about ingest integrity -- "every dollar in the
        # file landed somewhere in the model" -- so it is measured before the
        # status filter, which merely hides already-built cycles from the view.
        built_cycles = cycles
        if filters.statuses:
            cycles = [cycle for cycle in cycles if cycle.status in filters.statuses]

        # Capital is a state, not an event count: a position opened before the
        # window still has real money committed once the window begins.
        # Reconstructing it only from start-filtered transactions would show it
        # appearing from nothing partway through, understating capital until the
        # next in-window trade happens to touch that position -- the VOO/VEON/etc
        # style long-lived wheel is exactly the case this breaks. So capital is
        # rebuilt from the full history for the selected tickers/status/end date
        # (a start filter is a display crop, not history amputation) and only
        # cropped to `filters.start` afterwards, for the average and the chart.
        since = filters.start
        capital_transactions = [
            t for t in self.transactions if replace(filters, start=None).matches_transaction(t)
        ]
        capital_cycles = build_cycles(capital_transactions)[0] if capital_transactions else []
        if filters.statuses:
            capital_cycles = [cycle for cycle in capital_cycles if cycle.status in filters.statuses]

        # The capital snapshot reaches at least as far as the latest Positions
        # export, even past `through` -- `through` is pinned to the last
        # *transaction*, so a day with a fresh account download but no trade
        # (the common case: most days nothing happens) would otherwise have no
        # capital_series point for that date at all, and the frontend's
        # "not deployed" overlay (which matches a Positions snapshot date
        # against an exact capital_series day -- see notDeployedByDate in
        # app.js) would silently fail to show anything for it.
        #
        # Gated on `through >= self.last_date`, not on `filters.end is None`:
        # every non-"all history" preset (ytd, last 30 days, ...) sets
        # `filters.end` explicitly to `meta.data_last_date` (app.js's
        # applyPreset()), so gating on "no explicit end" would mean this
        # almost never fires under the app's own default view. What actually
        # distinguishes "stop exactly here" from "this happens to be as far
        # as the data goes" is whether `through` reaches the account's true
        # latest transaction (`self.last_date`, unfiltered by ticker/date) --
        # a deliberately historical window (a past calendar year, a ticker
        # filter whose last trade predates other tickers' activity) sits
        # strictly before it and is left alone.
        #
        # Kept as a separate variable (not a `through` reassignment) so P&L
        # figures -- open days and everything annualized against it -- stay
        # anchored to real trading activity, not inflated by trade-free days
        # that exist only because an export happened to be downloaded.
        capital_through = through
        if self.snapshots and through >= (self.last_date or through):
            latest_snapshot_date = max(s.as_of.date() for s in self.snapshots)
            if latest_snapshot_date > capital_through:
                capital_through = latest_snapshot_date

        # Stock Unrealized P&L (current_prices) and Total Position ROI's
        # dividend term (dividends) both apply to `cycles` -- the same
        # ticker/date/status-filtered set every other P&L figure here uses --
        # not `capital_cycles`, so a filtered-out ticker's dividends and
        # unrealized gains don't leak into the figures on screen.
        current_prices = self._refresh_price_marked()
        dividends = dividends_by_cycle(
            cycles, transactions, self._dividend_history(), self._untracked_shares_by_cycle()
        )
        earnings_in_view = self._build_earnings_in_view(
            self._open_positions or [], (self._trade_log or {}).get("wheels", []), date.today()
        )
        # {ticker: next-earnings ISO date} for every ticker with an open leg or
        # held shares -- the calendar does its own per-leg "before this expiry"
        # check; the workflow "Evaluate" rule keeps its simpler flag list.
        _earn_rows = {row["ticker"]: row for row in earnings_in_view["tickers"]}
        _earn_dates = {t: r["earnings_date"] for t, r in _earn_rows.items()}
        _earn_before_expiry = [
            row["ticker"] for row in earnings_in_view["tickers"] if row["before_expiry"]
        ]
        # Stamp the next-earnings date onto each Open option positions row (the
        # table shows an Earnings column with the same amber-within-14-days rule
        # as the candidate tables -- days counted from today, like they do).
        _today = date.today()
        for _row in self._open_positions or []:
            _ed = (_earn_rows.get(_row["underlying"]) or {}).get("earnings_date")
            _row["earnings_date"] = _ed
            _row["days_to_earnings"] = (date.fromisoformat(_ed) - _today).days if _ed else None

        # Fold Gap to Target (the Wheel price targets banner's own column)
        # and Shares Held onto every Open option positions row, and
        # synthesize a row -- strike, expiration and every other
        # leg-specific field left blank -- for any position with no open leg
        # at all, so the table is a full account snapshot rather than just
        # the legged rows: a wheel with a current phase (awaiting a call, or
        # ready for a fresh CSP entry) AND a plain position that's simply
        # holding shares with nothing written against them (a buy-and-hold
        # lot, or a wheel between phases) both get a row, distinguishable
        # from a real leg by their blank Type/Strike/Expiration. `wheels`
        # already covers every currently-open position: a closed cycle has
        # sold out of its shares, so `shares_held` is 0 and it is excluded
        # by the same check `_build_cc_candidates` uses. `self._open_positions`
        # itself gets only the two extra keys, in place: it was already
        # consumed above by the candidates/earnings builders and still feeds
        # assignment_risk / expiration_calendar / workflow below, none of
        # which expect a legless row, so the synthetic rows are appended only
        # to the payload copy built at the end of this method, not here.
        _wheels = (self._trade_log or {}).get("wheels", [])
        _wheels_by_cycle = {w["cycle_id"]: w for w in _wheels}
        wheel_targets_banner = self._build_wheel_targets_banner(_wheels, self._csp_to_enter)
        _wt_by_cycle = {w["cycle_id"]: w for w in wheel_targets_banner}
        for _row in self._open_positions or []:
            _wt = _wt_by_cycle.get(_row["cycle_id"])
            _row["gap_pct"] = _wt.get("gap_pct") if _wt else None
            _row["shares_held"] = (_wheels_by_cycle.get(_row["cycle_id"]) or {}).get("shares_held")
        _legged_cycles = {row["cycle_id"] for row in self._open_positions or []}
        _open_positions_for_payload = (self._open_positions or []) + [
            _no_contract_open_position_row(
                w,
                _wt_by_cycle.get(w["cycle_id"], {}).get("gap_pct"),
                _earn_rows.get(w["underlying"]),
                _today,
                self._prev_closes.get(w["underlying"]),
            )
            for w in _wheels
            if w["cycle_id"] not in _legged_cycles
            and (w["cycle_id"] in _wt_by_cycle or (w.get("shares_held") or 0.0) > 1e-9)
        ]
        # Cross-reference each row's `shares_held` (the wheel/cycle model's own
        # count -- only shares it can trace to a known lot) against the broker
        # Positions snapshot's real quantity for that ticker (same helper
        # `_build_cc_candidates` above uses). The gap is the same concept
        # `_build_net_worth`'s `untracked_equity_value` already names at the
        # portfolio level (shares bought before every loaded export begins)
        # -- surfaced per-row here too, so "shares held" in the Open option
        # positions table doesn't just quietly show a smaller number than the
        # broker reports with no way to tell why.
        _real_qty_by_symbol = self._real_share_quantities()
        for _row in _open_positions_for_payload:
            _held = _row.get("shares_held") or 0.0
            _real_qty = _real_qty_by_symbol.get(_row.get("underlying"))
            if _real_qty is not None and _real_qty - _held > 1e-6:
                _row["shares_untracked"] = round(_real_qty - _held, 4)
        # (The Trade Log's own wheel entries already carry `shares_untracked`
        # from _build_trade_log -- see _untracked_shares_by_cycle.)
        assignment_risk = assignment_mod.assignment_risk(
            self._open_positions or [], self._net_worth
        )
        # Assigned / called-away legs that closed over roughly the trailing six
        # months -- the calendar draws them as faded bars left of "today" (the
        # daily view still only reaches back two weeks; the weekly / monthly
        # views show the whole span).
        recent_closes = _recent_assigned_closes(
            self.all_cycles, _today - timedelta(days=182), self._company_names
        )
        # No `through` -- the calendar's "today" anchor is the real current date,
        # not a filtered end, so "how far ahead" reads honestly.
        expiration_calendar = expiration_mod.expiration_calendar(
            self._open_positions or [], _earn_dates, recent_closes=recent_closes
        )
        workflow = workflow_mod.classify_open_legs(
            self._open_positions or [], _earn_before_expiry
        )

        option_mark_prices = self._option_mark_prices()
        portfolio = portfolio_metrics(
            cycles,
            through,
            capital_cycles=capital_cycles,
            since=since,
            current_prices=current_prices,
            dividends_by_cycle=dividends,
            capital_through=capital_through,
            option_mark_prices=option_mark_prices,
        )
        capital = portfolio_capital_series(capital_cycles, capital_through, since)
        # "Right now," not "since": uses capital_cycles directly (uncropped by
        # `since`), the same state-scoped set capital_deployed_now/avg_capital/
        # peak_capital already use -- a single current-moment snapshot has no
        # display-crop analog the way a time series does.
        wheel_state = wheel_state_breakdown(capital_cycles, capital_through)

        # Cash flow is dated to each row's own event_date, not to the cycle it
        # eventually belongs to, so it is built straight from the (ticker/date)
        # filtered transaction slice -- the same one `cycles` came from -- rather
        # than from `cycles` itself. Collateral for the yield-% denominator reuses
        # `capital`, the same series the "Capital deployed" chart already shows,
        # so the two agree with each other.
        capital_points = [(point.day, point.total) for point in capital]
        cash_flow_rows = cf.monthly_cashflow_series(transactions, capital_points, through, since)
        cash_flow = {
            "months": cash_flow_rows,
            "weeks": cf.weekly_cashflow_series(transactions, through, since),
            "trailing": cf.range_summary(cash_flow_rows, capital_points, through),
        }

        # Periodic P/L histogram: realized-only flows (Net Premium / Closed P/L)
        # from the display-filtered `cycles`, matching `pnl_series`. `since` is
        # applied afterward as a pure display crop, since neither series carries
        # anything cumulative across buckets that a cropped-off earlier bucket
        # could be feeding.
        period_weeks = periodic_pl_series(cycles, through, "week")
        period_months = periodic_pl_series(cycles, through, "month")
        if since is not None:
            week_cutoff = since - timedelta(days=since.weekday())
            period_weeks = [row for row in period_weeks if date.fromisoformat(row["week_start"]) >= week_cutoff]
            period_months = [
                row for row in period_months if (row["year"], row["month"]) >= (since.year, since.month)
            ]
        period_pl = {"weeks": period_weeks, "months": period_months}

        portfolio_payload = {
            **{
                key: (_money(value) if isinstance(value, float) else value)
                for key, value in asdict(portfolio).items()
            },
            "first_date": _iso(portfolio.first_date),
            "last_date": _iso(portfolio.last_date),
            "win_rate_pct": portfolio.win_rate_pct,
            "roll_rate_pct": portfolio.roll_rate_pct,
            "mark_to_market_pl": _money(portfolio.mark_to_market_pl),
            "option_books": _money_books(portfolio.option_books),
        }
        dashboard_insights = portfolio_insights(
            portfolio_payload,
            (self._trade_log or {}).get("wheels", []),
            self._open_hedges or [],
            wheel_return=self._wheel_return,
            benchmark=self._benchmark,
            wheel_state=wheel_state,
        )

        return {
            "meta": {
                "source": " + ".join(os.path.basename(path) for path in self.csv_paths),
                "sources": [
                    {
                        **source,
                        "first_date": _iso(source["first_date"]),
                        "last_date": _iso(source["last_date"]),
                    }
                    for source in self.merge.sources
                ],
                "combined": self.merge.combined,
                "rows_parsed": self.merge.rows_parsed,
                "rows_kept": self.merge.rows_kept,
                "duplicates_removed": self.merge.duplicates_removed,
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "through": _iso(through),
                "data_first_date": _iso(self.first_date),
                "data_last_date": _iso(self.last_date),
                "available_tickers": self.available_tickers(),
                "statuses": ["ACTIVE", "NO_ACTIVITY", "CLOSED"],
                "transactions_in_slice": len(transactions),
                "transactions_total": len(self.transactions),
                "columns_swapped": any(report.columns_swapped for report in self.reports),
                "parse_warnings": [
                    f"{os.path.basename(path)}: {warning}"
                    for path, report in zip(self.csv_paths, self.reports)
                    for warning in report.warnings
                ],
                "engine_warnings": engine.warnings,
                "unmatched_closes": engine.unmatched_closes,
                "market_data_warnings": [
                    *dict.fromkeys(self._price_warnings),
                    *self._unpriced_share_warnings(current_prices),
                ],
                "filters": {
                    "tickers": filters.tickers,
                    "start": _iso(filters.start),
                    "end": _iso(filters.end),
                    "statuses": filters.statuses,
                },
            },
            "portfolio": portfolio_payload,
            "insights": dashboard_insights,
            "cycles": [
                _cycle_payload(
                    cycle,
                    through,
                    current_price=current_prices.get(cycle.underlying),
                    dividends=dividends.get(cycle.cycle_id, 0.0),
                    option_mark_prices=option_mark_prices,
                )
                for cycle in cycles
            ],
            "tickers": [
                {key: (_money(value) if isinstance(value, float) else value) for key, value in row.items()}
                for row in ticker_summary(
                    cycles,
                    through,
                    capital_cycles=capital_cycles,
                    since=since,
                    current_prices=current_prices,
                    dividends_by_cycle=dividends,
                    option_mark_prices=option_mark_prices,
                )
            ],
            "capital_series": [
                _capital_point(point)
                for point in capital
            ],
            "pnl_series": realized_pl_series(cycles),
            # Cumulative Wheel P/L chart: realized vs mark-to-market by date.
            "pnl_history": self._pnl_history(cycles, transactions, through, filters, portfolio),
            # Wheel-only realized P/L series, and the weekly PPD track built from
            # it. PPD's numerator is wheel-only (matches portfolio.profit_per_day
            # after the is_wheel split); its denominator spans every cycle, so
            # the last cum_ppd point equals the Performance tile exactly.
            # Wheel-book option cash only: the PPD numerator, so the chart's last
            # point equals the headline (wheel_option_realized_pl) exactly.
            "pnl_series_wheel": realized_pl_series([c for c in cycles if c.is_wheel], books={WHEEL_BOOK}),
            "ppd_series": weekly_ppd_series(
                realized_pl_series([c for c in cycles if c.is_wheel], books={WHEEL_BOOK}),
                day_intervals_from_iso(portfolio.wheel_open_intervals),
                through,
            ),
            "cash_flow": cash_flow,
            "period_pl": period_pl,
            "wheel_state": wheel_state,
            "reconciliation": _reconciliation(
                transactions, built_cycles, self.reports, engine.unmatched_cash
            ),
            "net_worth": self._net_worth,
            "benchmark": self._benchmark,
            "account_return": self._build_account_return(filters.start, filters.end),
            "wheel_return": self._wheel_return,
            "trade_log": self._trade_log,
            "open_hedges": self._open_hedges,
            "wheel_targets": wheel_targets_banner,
            "open_wheel_pl": open_wheel_pl_rows(_wheels),
            "open_positions": _open_positions_for_payload,
            "cc_candidates": self._cc_candidates,
            "csp_candidates": self._csp_candidates,
            # Raw past-wheel totals for every ticker, profitable or not, so a
            # cross-account merge (accounts._combine_csp_candidates) counts a
            # losing account's history instead of only the winners' rows.
            "csp_candidate_history": aggregate_csp_history((self._trade_log or {}).get("wheels", [])),
            "csp_to_enter": self._csp_to_enter or {},
            "support_risk": self._support_risk or {},
            "earnings_in_view": earnings_in_view,
            "assignment_risk": assignment_risk,
            "expiration_calendar": expiration_calendar,
            "recent_closes": recent_closes,
            "workflow": workflow,
        }
