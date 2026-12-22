"""Daily closes for any ticker, fetched with the standard library and cached
locally -- SPY for the benchmark comparison, any wheel underlying for Stock
Unrealized P&L.

The project is stdlib-only, so price history comes from Yahoo Finance's
no-key chart JSON endpoint via :mod:`urllib.request` rather than a
third-party market-data package -- this module (prices, plus the fundamentals
fetch at the bottom) is the only network access anywhere in this project.
(An earlier version of this module used Stooq's CSV endpoint; Stooq
now fronts that endpoint with a JavaScript bot challenge that a stdlib-only
fetch cannot solve, so it stopped returning usable data.) Each ticker gets
its own cache file under ``data/prices/`` (already gitignored) in a small
``date,close`` format of our own -- decoupled from Yahoo's own response
shape, which is read only at fetch time. SPY keeps its original, pre-existing
cache path (``data/spy_daily_closes.csv``) rather than moving under
``data/prices/`` with everything else, so an existing cache on disk keeps
working unchanged.

Nothing here ever raises past :func:`get_price_series`: a stale cache is used
when a refresh fails, and an empty result with an explanatory warning is
returned when there is neither a usable cache nor a working fetch, so a
missing internet connection -- or one ticker's fetch failing -- degrades just
that ticker's figures instead of crashing the dashboard.
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Sequence

from wheel.parser import _num, _parse_date
from wheel.paths import DATA_DIR as _DATA_DIR

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SPY_LEGACY_CACHE_NAME = "spy_daily_closes.csv"

# Yahoo serves plain JSON to a browser-like User-Agent; the stdlib default
# ("Python-urllib/3.x") gets a 404 on this endpoint.
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


class MarketDataError(RuntimeError):
    """A price fetch failed -- network, HTTP, or malformed response."""


@dataclass(frozen=True)
class PricePoint:
    """One daily bar. ``high``/``low``/``volume`` are ``None`` when the
    source row lacked them (a cache written before they were stored, or a
    session Yahoo only reports a close for) -- never filled with the close."""

    day: date
    close: float
    high: float | None = None
    low: float | None = None
    volume: float | None = None

    @property
    def has_range(self) -> bool:
        return self.high is not None and self.low is not None


# Class shares (Berkshire B, Brown-Forman B, ...) are spelled three ways:
# Fidelity's stock rows run the letters together (BRKB), its option symbols
# use a dot (-BRK.B260116P400), and Yahoo wants a dash (BRK-B). Yahoo answers
# BRKB and BRK.B with an error or an empty quote, so every Yahoo call goes
# through yahoo_symbol() while the app keeps the ledger's own spelling for
# its keys, display and cache files.
#
# A separator form (BRK.B, BRK/B, BRK-B) maps by pattern: one to five
# letters, a separator, one class letter. The run-together form can't be
# told apart by pattern (GOOGL and BFH are their own companies, not GOOG-L or
# BF-H), so only these known listings are mapped; each run-together spelling
# was checked to return nothing on Yahoo and its dash form to return data.
_CLASS_SHARE_SEPARATED_RE = re.compile(r"([A-Z]{1,5})[./-]([A-Z])")
_RUN_TOGETHER_CLASS_SHARES = {
    "BRKA": "BRK-A",
    "BRKB": "BRK-B",
    "BFA": "BF-A",
    "BFB": "BF-B",
    "HEIA": "HEI-A",
    "LENB": "LEN-B",
}


def yahoo_symbol(ticker: str) -> str:
    """The symbol Yahoo knows ``ticker`` by: class shares in Yahoo's dash
    form (BRK.B, BRK/B and BRKB all become BRK-B), anything else just
    trimmed and upper-cased. Used by every Yahoo fetch in this module; the
    callers' own ticker stays the key of every result and cache entry."""
    symbol = ticker.strip().upper()
    separated = _CLASS_SHARE_SEPARATED_RE.fullmatch(symbol)
    if separated:
        return f"{separated.group(1)}-{separated.group(2)}"
    return _RUN_TOGETHER_CLASS_SHARES.get(symbol, symbol)


def yahoo_chart_url(ticker: str, *, period2: int | None = None) -> str:
    """Yahoo's chart endpoint, full daily history from the ticker's first
    trading day through ``period2`` (Unix seconds, defaulting to now).

    ``period1=0`` plus an explicit ``interval=1d`` returns genuine daily
    bars for the ticker's entire history; ``range=max`` (Yahoo's other way to
    ask for "everything") silently downsamples to monthly bars instead, which
    is too coarse to resolve an arbitrary transaction date.
    """
    end = period2 if period2 is not None else int(time.time())
    return (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        f"{yahoo_symbol(ticker)}?period1=0&period2={end}&interval=1d"
    )


def _default_cache_path(ticker: str) -> str:
    if ticker.upper() == "SPY":
        return os.path.join(_DATA_DIR, _SPY_LEGACY_CACHE_NAME)
    return os.path.join(_DATA_DIR, "prices", f"{ticker.upper()}.csv")


# --------------------------------------------------------------------------
# Fetch
# --------------------------------------------------------------------------


def fetch_yahoo_chart(url: str, timeout: float = 10.0) -> str:
    """Download the raw chart JSON text. Any failure becomes a MarketDataError."""
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise MarketDataError(f"could not fetch {url}: {error}") from error


def parse_yahoo_chart(text: str) -> list[PricePoint]:
    """Yahoo's ``chart.result[0]`` JSON -> ascending PricePoints.

    A response with no parseable ``chart.result`` (an error payload, an
    unrecognized ticker, a bot-challenge HTML page mistakenly handed to this
    parser) raises MarketDataError rather than returning an empty list --
    unlike a genuinely empty trading calendar, which never happens for a real
    ticker, so an empty list here would misreport a broken fetch as "no
    prices exist" instead of surfacing the warning callers rely on. A day
    with a ``null`` close (a market holiday inside the requested range) is
    skipped, not fatal.

    Each bar's timestamp marks 9:30am US/Eastern -- always 13:30 or 14:30
    UTC depending on DST, i.e. still the same calendar date -- so resolving
    it via ``date.fromtimestamp(..., tz=timezone.utc)`` never shifts the
    trading day.

    Yahoo sometimes leaves the most recent session's close bar ``null`` for a
    while after that session has actually ended (rather than only for a real
    holiday), even though ``meta.regularMarketPrice`` already carries that
    session's final print. Dropping the bar in that case silently regresses
    "today's close" to the prior session, so when only the *last* bar is null,
    ``regularMarketPrice`` fills it in instead of skipping it.
    """
    try:
        result = json.loads(text)["chart"]["result"][0]
        timestamps = result["timestamp"]
        quote = result["indicators"]["quote"][0]
        closes = quote["close"]
        meta = result.get("meta") or {}
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as error:
        raise MarketDataError(f"unrecognized Yahoo Finance chart response: {error}") from error

    # High/low/volume ride along in the same response; any of them may be
    # absent (or null on a given day) without making the close unusable.
    def _column(name: str) -> list:
        values = quote.get(name)
        return values if isinstance(values, list) and len(values) == len(closes) else [None] * len(closes)

    highs, lows, volumes = _column("high"), _column("low"), _column("volume")

    def _number(value: object) -> float | None:
        return float(value) if isinstance(value, (int, float)) else None

    points = [
        PricePoint(
            day=datetime.fromtimestamp(ts, tz=timezone.utc).date(),
            close=close,
            high=_number(high),
            low=_number(low),
            volume=_number(volume),
        )
        for ts, close, high, low, volume in zip(timestamps, closes, highs, lows, volumes)
        if close is not None
    ]

    if timestamps and closes[-1] is None:
        last_price = meta.get("regularMarketPrice")
        if last_price is not None:
            last_day = datetime.fromtimestamp(timestamps[-1], tz=timezone.utc).date()
            if not points or points[-1].day < last_day:
                points.append(PricePoint(day=last_day, close=float(last_price)))

    points.sort(key=lambda point: point.day)
    return points


# --------------------------------------------------------------------------
# Cache
# --------------------------------------------------------------------------


# A price cache holds thousands of rows per ticker and a server start reads
# every ticker's file, so the general broker-cell parsers dominated start-up
# (two strptime calls per row, since "%m/%d/%Y" is tried first). save_cache
# only ever writes ISO dates and plain floats: these try exactly that first and
# hand anything else to the general parser, so every cell reads as it always did.
def _cache_date(cell: str) -> date | None:
    if len(cell) == 10 and cell[4] == "-" and cell[7] == "-":
        try:
            return date.fromisoformat(cell)
        except ValueError:
            pass
    return _parse_date(cell)


def _cache_num(cell: str) -> float | None:
    try:
        return float(cell)
    except ValueError:
        return _num(cell)


def load_cache(cache_path: str) -> list[PricePoint]:
    """Reads both cache layouts: the original ``date,close`` and the current
    ``date,close,high,low,volume`` (close stays second so either reads the
    same close). An empty extra cell is ``None``, not zero."""
    if not os.path.isfile(cache_path):
        return []
    points: list[PricePoint] = []
    with open(cache_path, "r", encoding="utf-8") as handle:
        for line in handle:
            cells = line.strip().split(",")
            if len(cells) not in (2, 5):
                continue
            day = _cache_date(cells[0])
            close = _cache_num(cells[1])
            if day is None or close is None:
                continue
            high = low = volume = None
            if len(cells) == 5:
                high, low, volume = (_cache_num(cell) if cell else None for cell in cells[2:5])
            points.append(PricePoint(day=day, close=close, high=high, low=low, volume=volume))
    points.sort(key=lambda point: point.day)
    return points


def save_cache(points: Sequence[PricePoint], cache_path: str) -> None:
    os.makedirs(os.path.dirname(cache_path), exist_ok=True)

    def _cell(value: float | None) -> str:
        return "" if value is None else str(value)

    with open(cache_path, "w", encoding="utf-8") as handle:
        for point in sorted(points, key=lambda p: p.day):
            if point.high is None and point.low is None and point.volume is None:
                handle.write(f"{point.day.isoformat()},{point.close}\n")
            else:
                handle.write(
                    f"{point.day.isoformat()},{point.close},{_cell(point.high)},{_cell(point.low)},{_cell(point.volume)}\n"
                )


# A cache with no high/low on any of its most recent bars predates OHLC
# storage. Callers that need daily ranges (support detection) treat it as
# stale so it is refetched once, rather than reading closes as lows.
_OHLC_PROBE_BARS = 5


def _has_daily_ranges(points: Sequence[PricePoint]) -> bool:
    return any(point.has_range for point in points[-_OHLC_PROBE_BARS:])


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------


# Per-process, per-session memo of resolved series, keyed by cache-file path. A
# long-lived server builds the dashboard once per account (six-plus times for
# the Combined view) and every build asks for the same tickers; without this
# each build re-reads every cache file and, on a stale day, re-fetches every
# ticker once per account. The memo is only trusted for the current
# _most_recent_session_day(), not the raw calendar date, so it can't paper
# over a session that closes while the process keeps running -- the first
# build after the close still refreshes once, and tomorrow's first build
# does too. Bypassed entirely when a caller injects ``fetch``/``cache_path``
# (tests), so it never leaks across them.
_SERIES_MEMO: dict[str, tuple[date, list["PricePoint"]]] = {}


def _sessions_elapsed(last_day: date, today: date) -> int:
    """Weekday count in ``(last_day, today]`` -- how many regular-session
    closes could exist that ``last_day`` does not yet cover.

    Using this instead of a raw calendar-day delta stops a Friday close from
    reading as "stale" all weekend (Sat/Sun add nothing to fetch), which was
    turning every Saturday-through-Monday dashboard load into a full re-fetch
    of every ticker. Market holidays are not modelled -- at worst that costs
    one redundant fetch a year per ticker, not worth a holiday calendar in a
    stdlib-only project.
    """
    if last_day >= today:
        return 0
    sessions = 0
    day = last_day
    while day < today:
        day += timedelta(days=1)
        if day.weekday() < 5:
            sessions += 1
    return sessions


# The regular session closes at 4pm US/Eastern. Session checks run on
# Eastern wall time (``_eastern_now``), never this machine's local clock: on
# a Pacific-time box "4pm local" is three hours after the close, and a
# 12:28pm Pacific fetch (3:28pm Eastern, still trading) was saved as that
# day's close and never refetched (AVAV Dec 18 2026: $136.695 cached, $137.33
# real close).
_MARKET_CLOSE_EASTERN_HOUR = 16

# US/Eastern offsets. The project is stdlib-only and Windows ships no IANA
# tz database for zoneinfo, so the US daylight-saving rule (since 2007:
# 2am local on the second Sunday of March to 2am local on the first Sunday
# of November) is applied directly.
_EASTERN_STANDARD_OFFSET = timedelta(hours=-5)
_EASTERN_DAYLIGHT_OFFSET = timedelta(hours=-4)


def _nth_sunday(year: int, month: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))


def _to_eastern(moment: datetime) -> datetime:
    """``moment`` (timezone-aware) as naive US/Eastern wall time."""
    utc = moment.astimezone(timezone.utc).replace(tzinfo=None)
    year = utc.year
    # Both switches happen at 2am local: 7am UTC in March (from EST), 6am
    # UTC in November (from EDT).
    dst_start = datetime.combine(_nth_sunday(year, 3, 2), datetime.min.time()) + timedelta(hours=7)
    dst_end = datetime.combine(_nth_sunday(year, 11, 1), datetime.min.time()) + timedelta(hours=6)
    offset = _EASTERN_DAYLIGHT_OFFSET if dst_start <= utc < dst_end else _EASTERN_STANDARD_OFFSET
    return utc + offset


def _eastern_now() -> datetime:
    return _to_eastern(datetime.now(timezone.utc))


def _most_recent_session_day(now: datetime) -> date:
    """The last regular session whose close should be treated as final by
    ``now``, naive US/Eastern wall time (see ``_eastern_now``).

    Before the session-aware fix, staleness was checked against the raw
    calendar date: a dashboard opened mid-session would fetch once, cache
    whatever intraday print Yahoo returned *as if it were the close*, and --
    because that cache file now had an entry dated "today" -- never refresh
    again for the rest of the day, even hours after the real close posted.
    Resolving "today" to the most recently *completed* session instead means
    an intraday fetch never gets written down as a same-day cache hit in the
    first place: the cache stays pinned to the prior session's close until
    the market has actually closed, at which point the next load fetches
    once more and that becomes the new, correct, final entry.
    """
    day = now.date()
    if now.hour < _MARKET_CLOSE_EASTERN_HOUR:
        day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def latest_completed_session(now: datetime | None = None) -> date:
    """The newest regular session whose close is final by ``now`` (naive
    US/Eastern wall time; default: the current time in New York) -- the same
    rule the daily-price cache uses, so a quote is judged stale against the
    same calendar everywhere."""
    return _most_recent_session_day(now or _eastern_now())


def latest_price_day(now: datetime | None = None) -> date:
    """The session a live quote taken at ``now`` belongs to: today once the
    market has opened, otherwise the last completed session."""
    now = now or _eastern_now()
    if now.weekday() < 5 and (now.hour, now.minute) >= (9, 30):
        return now.date()
    return latest_completed_session(now)


def _cache_ends_mid_session(points: Sequence["PricePoint"], cache_path: str) -> bool:
    """Whether the cache's last bar was written before that day's close, so
    it holds an intraday price rather than the close. The file's write time
    is the only record of when the bar was fetched (the CSV has no column for
    it); a cache that can't be dated is taken as final, as it always was."""
    if not points:
        return False
    try:
        written = _to_eastern(datetime.fromtimestamp(os.path.getmtime(cache_path), tz=timezone.utc))
    except OSError:
        return False
    close = datetime.combine(points[-1].day, datetime.min.time()) + timedelta(hours=_MARKET_CLOSE_EASTERN_HOUR)
    return written < close


def get_price_series(
    ticker: str = "SPY",
    *,
    fetch: Callable[[], str] | None = None,
    cache_path: str | None = None,
    max_age_days: int = 0,
    force_refresh: bool = False,
    local_only: bool = False,
    require_ranges: bool = False,
) -> tuple[list[PricePoint], list[str]] | None:
    """The best available daily-close series for ``ticker``, refreshing the
    cache when stale.

    ``require_ranges``: also treat a cache (or memo) with no daily high/low
    on its latest bars as stale -- one written before those were stored --
    so callers that need ranges get a single refetch instead of closes only.
    If that refetch fails the close-only series is still returned, with a
    warning, exactly like any other failed refresh.

    With ``local_only=True`` the network is never touched: returns the resolved
    series when it can be answered from the in-process memo or a still-fresh
    cache file, or ``None`` when a fetch would otherwise be needed (so the
    caller can batch those). Every other path returns a ``(points, warnings)``
    tuple and never raises.

    Never raises. Order of attempts:

    1. If ``force_refresh`` is set, or no cache exists, or more than
       ``max_age_days`` regular market sessions (weekdays) have closed since
       the cache's last point, try ``fetch()``. The default 0 fetches each
       session's close once it has posted; the old default of 1 left the
       latest close missing until the next session also closed, so a chart
       row on that day silently used the close before it. On success the parsed series
       is cached and returned with no warning.
    2. If the fetch was skipped (cache already fresh), the cache is returned
       as-is, no warning.
    3. If the fetch was attempted and failed, fall back to the existing cache
       (stale but usable) with one warning naming the failure.
    4. If there is no cache and the fetch failed, return ``([], [warning])`` --
       callers must treat an empty series as "unavailable for this ticker,"
       and one ticker failing never affects another's already-cached series.

    ``fetch`` and ``cache_path`` default to Yahoo Finance and this ticker's
    own cache file (see :func:`yahoo_chart_url`, :func:`_default_cache_path`)
    when omitted; tests inject both to avoid any real network access.

    Staleness (and the memo) are keyed off :func:`_most_recent_session_day`,
    not the raw calendar date -- a cache already dated "today" from an
    intraday fetch is still stale until that session has actually closed, so
    a same-day snapshot never gets mistaken for the close for the rest of
    the day. See that function's docstring for why.
    """
    memoable = fetch is None and cache_path is None and not force_refresh
    path = cache_path or _default_cache_path(ticker)
    fetch = fetch or (lambda: fetch_yahoo_chart(yahoo_chart_url(ticker)))
    session_day = _most_recent_session_day(_eastern_now())

    if memoable:
        memo = _SERIES_MEMO.get(path)
        if memo is not None and memo[0] == session_day and (not require_ranges or _has_daily_ranges(memo[1])):
            return list(memo[1]), []

    cached = load_cache(path)
    stale = (
        force_refresh
        or not cached
        or _sessions_elapsed(cached[-1].day, session_day) > max_age_days
        or (require_ranges and not _has_daily_ranges(cached))
        # A bar fetched while its session was still trading is an intraday
        # price, not the close: refetch it once that session has closed.
        or (cached[-1].day <= session_day and _cache_ends_mid_session(cached, path))
    )
    if not stale:
        if memoable:
            _SERIES_MEMO[path] = (session_day, cached)
        return cached, []

    if local_only:
        return None

    try:
        points = parse_yahoo_chart(fetch())
    except MarketDataError as error:
        if cached:
            return cached, [f"could not refresh {ticker} prices, using cached data through {cached[-1].day}: {error}"]
        return [], [f"could not fetch {ticker} prices and no cached data is available: {error}"]

    if not points:
        if cached:
            return cached, [f"{ticker} price fetch returned no usable rows; using cached data"]
        return [], [f"{ticker} price fetch returned no usable rows and no cached data is available"]

    save_cache(points, path)
    if memoable:
        _SERIES_MEMO[path] = (session_day, points)
    return points, []


def price_on_or_before(points: Sequence[PricePoint], day: date) -> PricePoint | None:
    """Nearest prior-or-equal trading-day close, or None before the series starts."""
    if not points:
        return None
    index = bisect_right(points, day, key=lambda point: point.day) - 1
    if index < 0:
        return None
    return points[index]


# Money-market funds whose share price is fixed at $1.00. Yahoo serves only
# about the last month of daily closes for them (its firstTradeDate moves
# forward with time), so older dates have no fetched price at all.
#
# A fund belongs here only when both hold:
#   1. It is a government money-market fund, which SEC Rule 2a-7 lets keep a
#      stable $1.00 net asset value. Being tagged MONEYMARKET by Yahoo is not
#      enough: some institutional money-market funds have a floating price.
#   2. The loaded data agrees: every share trade in the broker history was
#      filled at $1.00 (Dec 2026: SPAXX 56 of 56, FDRXX 8 of 8, both |Amount| /
#      Quantity and the Price column) and so was every close Yahoo returned.
# Never add a ticker just to clear a missing-price warning.
STABLE_NAV_FUNDS: dict[str, float] = {
    "SPAXX": 1.00,  # Fidelity Government Money Market Fund
    "FDRXX": 1.00,  # Fidelity Government Cash Reserves
}

# Fund share prices are published to four decimals ($1.0000).
_NAV_DECIMALS = 4


def stable_nav(ticker: str, points: Sequence[PricePoint]) -> float | None:
    """The fixed share price of a :data:`STABLE_NAV_FUNDS` fund, for a date
    no fetched close covers; None for every other ticker.

    ``points`` are the fund's fetched closes. If any of them is not the fixed
    price, the fund's price has moved and the rule no longer holds, so this
    returns None and the date stays unpriced rather than assumed.
    """
    nav = STABLE_NAV_FUNDS.get(ticker.strip().upper())
    if nav is None or any(round(point.close, _NAV_DECIMALS) != nav for point in points):
        return None
    return nav


# --------------------------------------------------------------------------
# Fundamentals -- market cap, 10-day average volume, security type, and the
# next earnings date, from Yahoo's quote endpoint. Same contract as prices:
# cached locally (``data/fundamentals_cache.json``), refreshed when stale,
# and never raised past the public entry point -- a fetch failure just leaves
# the affected tickers "unknown" (the CSP-candidate filter shows them flagged
# rather than hidden). ``data/fundamentals.json`` / ``data/earnings.json``
# stay as hand-maintained per-field overrides on top of what's fetched here.
# --------------------------------------------------------------------------

_FUNDAMENTALS_CACHE_PATH = os.path.join(_DATA_DIR, "fundamentals_cache.json")
# Yahoo's quoteType for a symbol it doesn't recognise.
_UNKNOWN_QUOTE_TYPE = "NONE"
_QUOTE_URL = "https://query2.finance.yahoo.com/v7/finance/quote"
_CRUMB_URL = "https://query2.finance.yahoo.com/v1/test/getcrumb"
_COOKIE_URL = "https://fc.yahoo.com/"

# Fund names that mean "not an ordinary ETF you'd wheel".
_LEVERAGED_RE = re.compile(
    r"\b(?:ultra(?:pro)?|[1-9](?:\.5)?x|-[1-9]x|leveraged|geared|"
    r"bull\s+[2-9]x|bear\s+[2-9]x|(?:bull|bear)\s+[2-9]x)\b",
    re.IGNORECASE,
)
_INVERSE_RE = re.compile(r"\b(?:inverse|-1x|short)\b", re.IGNORECASE)
# Yahoo tags many closed-end funds as EQUITY; a name ending "... Fund" gives
# them away (operating companies almost never do).
_FUND_NAME_RE = re.compile(r"\bfund\b", re.IGNORECASE)

# Per-process Yahoo auth (cookie jar opener + crumb). Fetched once; a failure
# is remembered as (None, None) so a broken run doesn't retry the handshake
# on every ticker batch.
_YAHOO_AUTH: tuple[urllib.request.OpenerDirector | None, str | None] | None = None


@dataclass(frozen=True)
class Fundamentals:
    """What the CSP-candidate filter needs about a ticker. ``as_of`` is the
    fetch date; every other field may be ``None`` when Yahoo didn't carry it."""

    ticker: str
    as_of: date
    market_cap_b: float | None = None
    avg_vol_10d_m: float | None = None
    quote_type: str | None = None  # Yahoo's raw: EQUITY / ETF / MUTUALFUND / ...
    kind: str | None = None  # mapped: common / etf / leveraged_etf / mutual_fund / ...
    earnings_date: date | None = None
    long_name: str | None = None


def _leverage_kind(name: str | None, quote_type: str | None) -> str | None:
    """Map Yahoo's ``quoteType`` (+ the fund name) to one of the ``type``
    values ``wheel.api._EXCLUDED_TYPES`` / the CSP filter understand."""
    qt = (quote_type or "").upper()
    if qt == "EQUITY":
        return "closed_end_fund" if name and _FUND_NAME_RE.search(name) else "common"
    if qt == "ETF":
        if name and _INVERSE_RE.search(name):
            return "inverse_etf"
        if name and _LEVERAGED_RE.search(name):
            return "leveraged_etf"
        return "etf"
    if qt in ("MUTUALFUND", "MONEYMARKET"):
        return "mutual_fund"
    return None


def _epoch_to_date(value: object) -> date | None:
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).date()  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _epoch_to_datetime(value: object) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _yahoo_auth() -> tuple[urllib.request.OpenerDirector | None, str | None]:
    """A cookie-jar opener plus a matching crumb -- Yahoo's quote endpoint
    rejects requests without both. Memoized for the process; on any failure
    returns ``(None, None)`` and callers fall back to a crumbless request
    (which usually 401s, handled as a normal fetch failure)."""
    global _YAHOO_AUTH
    if _YAHOO_AUTH is not None:
        return _YAHOO_AUTH
    try:
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        opener.addheaders = [("User-Agent", _USER_AGENT)]
        try:
            opener.open(_COOKIE_URL, timeout=10.0)
        except urllib.error.HTTPError:
            pass  # 404 is expected; we only want the Set-Cookie it carries
        with opener.open(_CRUMB_URL, timeout=10.0) as response:
            crumb = response.read().decode("utf-8", errors="replace").strip()
        if not crumb or "<" in crumb:  # an HTML challenge page, not a crumb
            raise MarketDataError("no crumb")
        _YAHOO_AUTH = (opener, crumb)
    except (urllib.error.URLError, OSError, ValueError, MarketDataError):
        _YAHOO_AUTH = (None, None)
    return _YAHOO_AUTH


def _yahoo_get(url: str, params: dict[str, str] | None = None, *, timeout: float, error_context: str) -> str:
    """Shared GET plumbing for every Yahoo endpoint this module calls: attach
    the cached cookie/crumb (falling back to a plain request if that
    handshake ever failed), fetch the URL, and decode the body as text.
    Raises MarketDataError on any transport failure, naming what was being
    fetched (``error_context``) in the message.
    """
    opener, crumb = _yahoo_auth()
    query = dict(params or {})
    if crumb:
        query["crumb"] = crumb
    if query:
        url = f"{url}?{urllib.parse.urlencode(query)}"
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    opener = opener or urllib.request.build_opener()
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise MarketDataError(f"could not fetch {error_context}: {error}") from error


def fetch_yahoo_quotes(tickers: Sequence[str], timeout: float = 10.0) -> str:
    """Raw JSON text from Yahoo's batched quote endpoint. MarketDataError on
    any transport failure (the crumb handshake included)."""
    symbols = ",".join(sorted({yahoo_symbol(t) for t in tickers}))
    return _yahoo_get(_QUOTE_URL, {"symbols": symbols}, timeout=timeout, error_context=f"quotes for {symbols}")


def parse_yahoo_quotes(text: str) -> dict[str, dict]:
    """Yahoo ``quoteResponse.result`` -> ``{YAHOO SYMBOL: raw quote dict}``
    (look a ticker up with :func:`yahoo_symbol`: BRKB's row is under BRK-B). Raises
    MarketDataError on a response with no parseable ``quoteResponse`` (an error
    payload or a challenge page), the same way :func:`parse_yahoo_chart` does."""
    try:
        results = json.loads(text)["quoteResponse"]["result"]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise MarketDataError(f"unrecognized Yahoo quote response: {error}") from error
    out: dict[str, dict] = {}
    for row in results or []:
        symbol = str(row.get("symbol", "")).upper()
        if symbol:
            out[symbol] = row
    return out


def get_last_prices(
    tickers: Sequence[str],
    *,
    fetch: Callable[[Sequence[str]], str] | None = None,
) -> tuple[dict[str, float | None], list[str]]:
    """Live last-trade price for each of ``tickers`` -- Yahoo's batched quote
    endpoint's ``regularMarketPrice``, one HTTP round trip for the whole list
    (the same endpoint :func:`get_fundamentals` uses for market cap etc.).

    Unlike :func:`get_price_series`, this is never cached to disk or memoized
    in-process: a live price is only ever "fresh right now," so there is
    nothing meaningful to cache here. A caller that wants to avoid re-fetching
    on every request (a long-lived Dashboard instance serving many page loads)
    is responsible for its own short-TTL cache around this call.

    Never raises. A fetch failure (network, auth, a malformed response) marks
    every ticker ``None`` with one warning; a ticker present in the response
    but missing ``regularMarketPrice`` (delisted, before its first trade,
    Yahoo just doesn't have one) is ``None`` too, with no warning of its own.
    Callers fall back to the last daily close for any ticker that comes back
    ``None``.
    """
    tickers = sorted({t.upper() for t in tickers if t})
    if not tickers:
        return {}, []
    fetch = fetch or fetch_yahoo_quotes
    try:
        quotes = parse_yahoo_quotes(fetch(tickers))
    except MarketDataError as error:
        return {t: None for t in tickers}, [
            f"could not fetch last prices for {len(tickers)} ticker(s): {error}"
        ]
    out: dict[str, float | None] = {}
    for ticker in tickers:
        row = quotes.get(yahoo_symbol(ticker))
        price = row.get("regularMarketPrice") if row else None
        out[ticker] = float(price) if isinstance(price, (int, float)) else None
    return out, []


def _fundamentals_from_quote(ticker: str, row: dict, as_of: date) -> Fundamentals:
    name = row.get("longName") or row.get("shortName")
    cap = row.get("marketCap")
    vol = row.get("averageDailyVolume10Day") or row.get("averageDailyVolume3Month")
    quote_type = row.get("quoteType")
    earn = _epoch_to_date(row.get("earningsTimestampStart") or row.get("earningsTimestamp"))
    return Fundamentals(
        ticker=ticker,
        as_of=as_of,
        market_cap_b=round(cap / 1e9, 4) if isinstance(cap, (int, float)) and cap > 0 else None,
        avg_vol_10d_m=round(vol / 1e6, 4) if isinstance(vol, (int, float)) and vol > 0 else None,
        quote_type=quote_type,
        kind=_leverage_kind(name, quote_type),
        earnings_date=earn,
        long_name=name,
    )


# One lock for every JSON cache file this module writes. The dashboard
# serves requests on many threads, and two builds can refresh the same cache
# at once: each update re-reads the file, merges its new entries and replaces
# the file while holding this lock, so neither write drops the other's
# entries. Reads take it too, because on Windows a file that another thread
# has open can't be replaced. Re-entrant so an update can call the loaders.
_JSON_CACHE_LOCK = threading.RLock()


def _load_json_cache(path: str) -> tuple[dict, str | None]:
    """``(raw JSON object, warning)`` for a cache file. A missing file is
    ``({}, None)``; an unreadable or corrupt one (not JSON, or not a JSON
    object) is ``({}, warning)``, so a damaged cache only costs a refetch,
    never a build. Shared by the fundamentals and option-expirations caches --
    the rest of loading (turning each entry into a dataclass) differs per
    cache, so it stays in each cache's own load function."""
    name = os.path.basename(path)
    with _JSON_CACHE_LOCK:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except FileNotFoundError:
            return {}, None
        except (OSError, ValueError) as error:
            return {}, f"ignored unreadable cache file {name} ({error}); it will be refetched"
    if not isinstance(raw, dict):
        return {}, f"ignored cache file {name}: it does not hold a JSON object; it will be refetched"
    return raw, None


def _save_json_cache(serializable: dict, path: str) -> str | None:
    """Write a cache's already-JSON-shaped dict to disk atomically (a
    temporary file in the same folder, then ``os.replace``), so a reader
    never sees a half-written file. Returns a warning instead of raising
    when the write fails: the data just fetched is still used, it just
    isn't kept for next time."""
    text = json.dumps(serializable, indent=2, sort_keys=True) + "\n"
    folder = os.path.dirname(path) or "."
    with _JSON_CACHE_LOCK:
        try:
            os.makedirs(folder, exist_ok=True)
            handle_fd, temporary = tempfile.mkstemp(dir=folder, prefix=os.path.basename(path) + ".", suffix=".tmp")
            try:
                with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
                    handle.write(text)
                os.replace(temporary, path)
            except BaseException:
                try:
                    os.remove(temporary)
                except OSError:
                    pass
                raise
        except OSError as error:
            return f"could not save cache file {os.path.basename(path)}: {error}"
    return None


def _load_fundamentals_cache(path: str) -> tuple[dict[str, Fundamentals], str | None]:
    raw, warning = _load_json_cache(path)
    out: dict[str, Fundamentals] = {}
    for ticker, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        as_of = _parse_date(str(entry.get("as_of", "")))
        if as_of is None:
            continue
        out[ticker.upper()] = Fundamentals(
            ticker=ticker.upper(),
            as_of=as_of,
            market_cap_b=entry.get("market_cap_b"),
            avg_vol_10d_m=entry.get("avg_vol_10d_m"),
            quote_type=entry.get("quote_type"),
            kind=entry.get("kind"),
            earnings_date=_parse_date(str(entry.get("earnings_date", ""))),
            long_name=entry.get("long_name"),
        )
    return out, warning


def _save_fundamentals_cache(cache: dict[str, Fundamentals], path: str) -> str | None:
    serializable = {
        ticker: {
            "as_of": f.as_of.isoformat(),
            "market_cap_b": f.market_cap_b,
            "avg_vol_10d_m": f.avg_vol_10d_m,
            "quote_type": f.quote_type,
            "kind": f.kind,
            "earnings_date": f.earnings_date.isoformat() if f.earnings_date else None,
            "long_name": f.long_name,
        }
        for ticker, f in sorted(cache.items())
    }
    return _save_json_cache(serializable, path)


def _merge_fundamentals_cache(fresh: dict[str, Fundamentals], path: str) -> str | None:
    """Add ``fresh`` entries to the cache file, re-reading it under the lock
    so entries another thread saved since this build loaded it are kept."""
    with _JSON_CACHE_LOCK:
        latest, _ = _load_fundamentals_cache(path)
        latest.update(fresh)
        return _save_fundamentals_cache(latest, path)


def _quote_identifies_security(row: dict | None) -> bool:
    """Whether a quote row describes a real listing. Yahoo answers a symbol
    it doesn't know (BRKB rather than BRK-B) with ``quoteType: "NONE"`` and
    nothing else, which is a blank, not fundamentals."""
    if not row:
        return False
    quote_type = row.get("quoteType")
    return bool((quote_type and quote_type != _UNKNOWN_QUOTE_TYPE) or row.get("marketCap"))


def _fundamentals_stale(entry: Fundamentals | None, today: date, max_age_days: int) -> bool:
    if entry is None:
        return True
    # A blank cached before unknown symbols were rejected (see
    # _quote_identifies_security): refetch rather than serve it for weeks.
    if entry.quote_type == _UNKNOWN_QUOTE_TYPE and entry.market_cap_b is None:
        return True
    age = (today - entry.as_of).days
    if age >= max_age_days:
        return True
    # A known earnings date that's now in the past means the *next* one is out
    # there unfetched -- chase it, but no more than daily.
    if entry.earnings_date is not None and entry.earnings_date < today and age >= 1:
        return True
    # A stock that never got an earnings date at all: retry every few days
    # (an ETF / fund legitimately has none -- don't churn on those).
    if entry.earnings_date is None and entry.kind == "common" and age >= 3:
        return True
    return False


_DIVIDEND_HISTORY_CACHE_PATH = os.path.join(_DATA_DIR, "dividend_history_cache.json")


@dataclass(frozen=True)
class DividendEvent:
    """One dividend as Yahoo lists it: the ex-dividend date (shares held at
    the close of the day before it are paid) and the cash per share."""

    ex_date: date
    per_share: float


def dividend_history_url(ticker: str, *, period2: int | None = None) -> str:
    """Yahoo's chart endpoint asking only for dividend events, full history.
    Monthly bars keep the response small; each dividend event still carries
    its own exact ex-date."""
    end = period2 if period2 is not None else int(time.time())
    return (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        f"{yahoo_symbol(ticker)}?period1=0&period2={end}&interval=1mo&events=div"
    )


def parse_yahoo_dividends(text: str) -> list[DividendEvent]:
    """``chart.result[0].events.dividends`` -> ascending DividendEvents. A
    ticker that never paid a dividend has no ``events`` block: that is an
    empty list, not an error. A response with no parseable ``chart.result``
    raises MarketDataError. The event's ``date`` is the ex-date (09:30
    US/Eastern, so its UTC date is the trading day)."""
    try:
        result = json.loads(text)["chart"]["result"][0]
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as error:
        raise MarketDataError(f"unrecognized Yahoo Finance dividend response: {error}") from error
    raw = ((result or {}).get("events") or {}).get("dividends") or {}
    events = []
    for entry in raw.values() if isinstance(raw, dict) else ():
        ex_date = _epoch_to_date(entry.get("date")) if isinstance(entry, dict) else None
        amount = entry.get("amount") if isinstance(entry, dict) else None
        if ex_date is not None and isinstance(amount, (int, float)) and amount > 0:
            events.append(DividendEvent(ex_date=ex_date, per_share=float(amount)))
    return sorted(events, key=lambda event: event.ex_date)


def _load_dividend_history_cache(path: str) -> tuple[dict[str, tuple[date, list[DividendEvent]]], str | None]:
    raw, warning = _load_json_cache(path)
    out: dict[str, tuple[date, list[DividendEvent]]] = {}
    for ticker, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        as_of = _parse_date(str(entry.get("as_of", "")))
        if as_of is None:
            continue
        events = []
        for item in entry.get("events") or []:
            if isinstance(item, list) and len(item) == 2:
                ex_date = _parse_date(str(item[0]))
                if ex_date is not None and isinstance(item[1], (int, float)):
                    events.append(DividendEvent(ex_date=ex_date, per_share=float(item[1])))
        out[ticker.upper()] = (as_of, sorted(events, key=lambda event: event.ex_date))
    return out, warning


def get_dividend_history(
    tickers: Sequence[str],
    *,
    fetch: Callable[[str], str] | None = None,
    cache_path: str | None = None,
    max_age_days: int = 7,
    today: date | None = None,
) -> tuple[dict[str, list[DividendEvent]], list[str]]:
    """``({TICKER: dividend events}, warnings)``, from the local cache
    (``data/dividend_history_cache.json``) when it is under ``max_age_days``
    old, otherwise fetched from Yahoo, one request per ticker in parallel.
    Never raises: a failed fetch keeps any cached entry (with a warning), and
    a ticker with neither is simply absent, so its dividends are not split.
    ``fetch`` (ticker -> JSON text) and ``cache_path`` are injectable for tests.
    """
    path = cache_path or _DIVIDEND_HISTORY_CACHE_PATH
    fetch = fetch or (lambda ticker: fetch_yahoo_chart(dividend_history_url(ticker)))
    today = today or date.today()
    wanted = sorted({t.upper() for t in tickers if t})

    with _JSON_CACHE_LOCK:
        cache, load_warning = _load_dividend_history_cache(path)
    warnings: list[str] = [load_warning] if load_warning else []
    stale = [t for t in wanted if t not in cache or (today - cache[t][0]).days >= max_age_days]

    def _fetch_one(ticker: str) -> tuple[str, list[DividendEvent] | None, str | None]:
        try:
            return ticker, parse_yahoo_dividends(fetch(ticker)), None
        except MarketDataError as error:
            return ticker, None, f"could not fetch dividend history for {ticker}: {error}"

    fresh: dict[str, tuple[date, list[DividendEvent]]] = {}
    if stale:
        with ThreadPoolExecutor(max_workers=min(8, len(stale))) as pool:
            for ticker, events, warning in pool.map(_fetch_one, stale):
                if warning is not None:
                    warnings.append(warning)
                else:
                    fresh[ticker] = (today, events or [])
    if fresh:
        with _JSON_CACHE_LOCK:
            latest, _ = _load_dividend_history_cache(path)
            latest.update(fresh)
            save_warning = _save_json_cache(
                {
                    ticker: {
                        "as_of": as_of.isoformat(),
                        "events": [[event.ex_date.isoformat(), event.per_share] for event in events],
                    }
                    for ticker, (as_of, events) in sorted(latest.items())
                },
                path,
            )
        if save_warning:
            warnings.append(save_warning)
        cache.update(fresh)
    return {t: list(cache[t][1]) for t in wanted if t in cache}, warnings


_OPTION_EXPIRATIONS_CACHE_PATH = os.path.join(_DATA_DIR, "option_expirations_cache.json")
_OPTIONS_URL_TMPL = "https://query2.finance.yahoo.com/v7/finance/options/{ticker}"


@dataclass(frozen=True)
class OptionSchedule:
    """A ticker's known option expiration dates, as of the last fetch --
    enough to tell whether it lists weekly expirations or only the standard
    monthly (3rd-Friday-ish) cycle. See :func:`has_weekly_options`."""

    ticker: str
    as_of: date
    expirations: tuple[date, ...]


def fetch_yahoo_option_expirations(ticker: str, timeout: float = 10.0) -> str:
    """Raw JSON text from Yahoo's options-chain endpoint for one ticker.
    Unlike :func:`fetch_yahoo_quotes`, this endpoint isn't batchable across
    symbols -- one request per ticker. MarketDataError on any transport
    failure (the crumb handshake included)."""
    url = _OPTIONS_URL_TMPL.format(ticker=urllib.parse.quote(yahoo_symbol(ticker)))
    return _yahoo_get(url, timeout=timeout, error_context=f"option expirations for {ticker}")


def parse_yahoo_option_expirations(text: str) -> list[date]:
    """Yahoo ``optionChain.result[0].expirationDates`` -> sorted dates.
    Raises MarketDataError on a response with no parseable chain (an error
    payload, a challenge page, or a symbol with no listed options)."""
    try:
        result = json.loads(text)["optionChain"]["result"]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise MarketDataError(f"unrecognized Yahoo options response: {error}") from error
    if not result:
        raise MarketDataError("no options chain in Yahoo's response")
    raw_dates = result[0].get("expirationDates") or []
    return sorted({d for value in raw_dates if (d := _epoch_to_date(value)) is not None})


# In-process memo for _load_option_expirations_cache, keyed by path:
# (mtime last read, the parsed result). The dashboard rebuilds open
# positions roughly every 15s (the live-price TTL), which would otherwise
# re-read and re-parse this whole file that often even though it changes
# at most once every max_age_days. A cheap os.path.getmtime check skips
# the actual read+parse whenever the file hasn't changed since last time.
_option_expirations_memo: dict[str, tuple[float, dict[str, OptionSchedule]]] = {}


def _load_option_expirations_cache(path: str) -> tuple[dict[str, OptionSchedule], str | None]:
    """``(cache, warning)``. The cache is the caller's own copy: the memo
    behind it is shared by every request thread and must never be mutated."""
    with _JSON_CACHE_LOCK:
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return {}, None
        memoized = _option_expirations_memo.get(path)
        if memoized is not None and memoized[0] == mtime:
            return dict(memoized[1]), None
        raw, warning = _load_json_cache(path)
    if warning is not None:
        return {}, warning
    out: dict[str, OptionSchedule] = {}
    for ticker, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        as_of = _parse_date(str(entry.get("as_of", "")))
        if as_of is None:
            continue
        expirations = tuple(
            sorted(d for d in (_parse_date(str(x)) for x in entry.get("expirations") or []) if d is not None)
        )
        out[ticker.upper()] = OptionSchedule(ticker=ticker.upper(), as_of=as_of, expirations=expirations)
    _option_expirations_memo[path] = (mtime, out)
    return dict(out), None


def _save_option_expirations_cache(cache: dict[str, OptionSchedule], path: str) -> str | None:
    serializable = {
        ticker: {"as_of": s.as_of.isoformat(), "expirations": [d.isoformat() for d in s.expirations]}
        for ticker, s in sorted(cache.items())
    }
    with _JSON_CACHE_LOCK:
        warning = _save_json_cache(serializable, path)
        if warning is None:
            # Keep the in-process memo in step with what was just written, so
            # the very next read (this process, this ticker's freshly-saved
            # entry included) doesn't immediately re-read the file to learn
            # what it just wrote.
            _option_expirations_memo[path] = (os.path.getmtime(path), dict(cache))
    return warning


def _merge_option_expirations_cache(fresh: dict[str, OptionSchedule], path: str) -> str | None:
    """Add ``fresh`` entries to the cache file, re-reading it under the lock
    so entries another thread saved since this build loaded it are kept."""
    with _JSON_CACHE_LOCK:
        latest, _ = _load_option_expirations_cache(path)
        latest.update(fresh)
        return _save_option_expirations_cache(latest, path)


def _option_expirations_stale(entry: OptionSchedule | None, today: date, max_age_days: int) -> bool:
    if entry is None:
        return True
    if (today - entry.as_of).days >= max_age_days:
        return True
    # Every cached date has already passed: the weekly/monthly classification
    # is a stable trait of the ticker, but a roll needs at least one *future*
    # date to floor against, so this is worth refreshing early.
    if entry.expirations and all(d < today for d in entry.expirations):
        return True
    return False


def get_option_expirations(
    tickers: Sequence[str],
    *,
    fetch: Callable[[str], str] | None = None,
    cache_path: str | None = None,
    max_age_days: int = 21,
    local_only: bool = False,
    force_refresh: bool = False,
    today: date | None = None,
) -> tuple[dict[str, list[date]], list[str]]:
    """``({TICKER: sorted expiration dates}, warnings)`` for ``tickers``,
    refreshing the local cache when an entry is missing or stale. Never
    raises. One HTTP round trip per stale ticker -- see
    :func:`fetch_yahoo_option_expirations` -- run in parallel (like
    :func:`get_price_series`'s cache-miss fetches elsewhere) rather than one
    at a time, since this endpoint isn't batchable across symbols the way
    the quote endpoint is.

    ``fetch`` (ticker -> JSON text) and ``cache_path`` default to Yahoo and
    ``data/option_expirations_cache.json``; tests inject both.
    """
    path = cache_path or _OPTION_EXPIRATIONS_CACHE_PATH
    fetch = fetch or fetch_yahoo_option_expirations
    today = today or date.today()
    wanted = sorted({t.upper() for t in tickers if t})

    cache, load_warning = _load_option_expirations_cache(path)
    warnings: list[str] = [load_warning] if load_warning else []
    if local_only:
        return {t: list(cache[t].expirations) for t in wanted if t in cache}, warnings

    stale = [t for t in wanted if force_refresh or _option_expirations_stale(cache.get(t), today, max_age_days)]
    fresh: dict[str, OptionSchedule] = {}

    def _fetch_one(ticker: str) -> tuple[str, list[date] | None, str | None]:
        try:
            return ticker, parse_yahoo_option_expirations(fetch(ticker)), None
        except MarketDataError as error:
            return ticker, None, f"could not fetch option expirations for {ticker}: {error}"

    if stale:
        with ThreadPoolExecutor(max_workers=min(8, len(stale))) as pool:
            for ticker, expirations, warning in pool.map(_fetch_one, stale):
                if warning is not None:
                    warnings.append(warning)
                    continue
                fresh[ticker] = OptionSchedule(ticker=ticker, as_of=today, expirations=tuple(expirations or []))
    if fresh:
        cache.update(fresh)
        save_warning = _merge_option_expirations_cache(fresh, path)
        if save_warning:
            warnings.append(save_warning)

    return {t: list(cache[t].expirations) for t in wanted if t in cache}, warnings


def has_weekly_options(expirations: Sequence[date], today: date, *, horizon_days: int = 60) -> bool | None:
    """Whether ``expirations`` (a ticker's known/listed dates) shows weekly
    (or finer) granularity within the next ``horizon_days``, versus only the
    standard ~monthly cycle. ``None`` when there's too little data (fewer
    than two upcoming dates) to tell either way -- callers should treat that
    the same as "weekly" (the more common case) rather than as "monthly."

    A gap of 10 days or less between two consecutive near-term expirations
    only happens on a weekly (or biweekly) listing; a monthly-only ticker's
    gaps are always ~28-35 days.
    """
    near_term = sorted(d for d in expirations if today <= d <= today + timedelta(days=horizon_days))
    if len(near_term) < 2:
        return None
    return any((b - a).days <= 10 for a, b in zip(near_term, near_term[1:]))


# --------------------------------------------------------------------------
# Option chain quotes -- strike-level bid/ask/implied-volatility, the input
# wheel.optionsmath needs to derive Greeks for a long DITM position. Same
# endpoint as the expiration-dates fetch above, just read further and with
# an explicit ``date`` so Yahoo returns one specific expiration's strikes
# instead of only the nearest one. Deliberately *not* cached to disk or
# memoized here, mirroring get_last_prices: a quote (and the Greeks derived
# from it) is only ever "fresh right now," so there is nothing meaningful to
# persist across requests. A caller wanting to avoid refetching within a
# short window (a long-lived Dashboard serving many page loads) is
# responsible for its own short-TTL cache around this call, exactly as
# Dashboard._current_prices() already is for the live stock price.
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class OptionContractQuote:
    """One contract's live quote off Yahoo's option-chain endpoint. Any of
    ``bid``/``ask``/``last_price``/``implied_volatility`` may be ``None`` --
    Yahoo omits a field for a contract with no recent trade or quote."""

    contract_symbol: str
    strike: float
    right: str  # "C" | "P"
    bid: float | None
    ask: float | None
    last_price: float | None
    last_trade_date: datetime | None
    implied_volatility: float | None
    in_the_money: bool | None
    # Contract-level liquidity, when Yahoo carries it: open contracts (as of
    # the prior session) and contracts traded today. Yahoo omits ``volume``
    # for a contract with no trade yet today, so ``None`` means "not
    # reported", never zero.
    open_interest: int | None = None
    volume: int | None = None


@dataclass(frozen=True)
class OptionChainSnapshot:
    """One ticker's full chain for one expiration date.

    The response carries two clocks. ``underlying_time`` is when
    ``underlying_price`` was quoted, and Yahoo serves that price in real time.
    The contracts' bids and asks come from the free options feed, which runs
    about 15 minutes behind it, and Yahoo sends no timestamp for them; use
    :attr:`options_as_of` for their age, never ``underlying_time``.
    """

    ticker: str
    expiration: date
    underlying_price: float | None
    underlying_time: datetime | None
    contracts: tuple[OptionContractQuote, ...]

    @property
    def options_as_of(self) -> datetime | None:
        """Best evidence of when the option prices are from: the newest trade
        on any contract in this chain. On a busy chain (SPY trades every
        second) that is the feed's own clock. On a quiet one it reads older
        than the quotes may really be, which errs toward "recheck before
        trading", never toward calling old prices current. ``None`` when no
        contract reports a trade."""
        return max((c.last_trade_date for c in self.contracts if c.last_trade_date is not None), default=None)

    def contract(self, strike: float, right: str) -> OptionContractQuote | None:
        for candidate in self.contracts:
            if candidate.right == right and abs(candidate.strike - strike) < 0.005:
                return candidate
        return None


def fetch_yahoo_option_chain(ticker: str, expiration: date, timeout: float = 10.0) -> str:
    """Raw JSON text for one ticker's option chain on one expiration date.
    Yahoo snaps the ``date`` query param to whichever listed expiration it
    lands on (not a documented exact contract), so :func:`parse_yahoo_option_chain`
    confirms which date actually came back rather than trusting this to have
    asked for the right one. MarketDataError on any transport failure (the
    crumb handshake included), the same as every other fetch in this module.
    """
    epoch = int(datetime.combine(expiration, datetime.min.time(), tzinfo=timezone.utc).timestamp())
    url = _OPTIONS_URL_TMPL.format(ticker=urllib.parse.quote(yahoo_symbol(ticker)))
    return _yahoo_get(
        url,
        {"date": str(epoch)},
        timeout=timeout,
        error_context=f"option chain for {ticker} {expiration.isoformat()}",
    )


def _parse_option_contract(raw: dict, right: str) -> OptionContractQuote | None:
    strike = raw.get("strike")
    symbol = raw.get("contractSymbol")
    if not isinstance(strike, (int, float)) or not symbol:
        return None
    iv = raw.get("impliedVolatility")
    return OptionContractQuote(
        contract_symbol=str(symbol),
        strike=float(strike),
        right=right,
        bid=float(raw["bid"]) if isinstance(raw.get("bid"), (int, float)) else None,
        ask=float(raw["ask"]) if isinstance(raw.get("ask"), (int, float)) else None,
        last_price=float(raw["lastPrice"]) if isinstance(raw.get("lastPrice"), (int, float)) else None,
        last_trade_date=_epoch_to_datetime(raw.get("lastTradeDate")),
        implied_volatility=float(iv) if isinstance(iv, (int, float)) and iv > 0 else None,
        in_the_money=bool(raw["inTheMoney"]) if isinstance(raw.get("inTheMoney"), bool) else None,
        open_interest=_non_negative_count(raw.get("openInterest")),
        volume=_non_negative_count(raw.get("volume")),
    )


def _non_negative_count(raw: object) -> int | None:
    """A contract count from the chain, or ``None`` when missing or not a
    sensible count (``bool`` is excluded: it is an ``int`` subclass)."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw < 0 or raw != raw:
        return None
    return int(raw)


def parse_yahoo_option_chain(text: str, expiration: date, *, ticker: str | None = None) -> OptionChainSnapshot:
    """Yahoo's ``optionChain.result[0]`` -> the one ``options`` group whose
    own ``expirationDate`` resolves closest to ``expiration`` (a response can
    carry more than one date's worth of strikes; which one Yahoo treats as
    "the" match for the requested ``date`` isn't documented, so the closest
    group is picked explicitly rather than assumed to be ``options[0]``).
    MarketDataError on an unparseable response, or when no group resolves
    within a day of ``expiration`` (a delisted ticker, or a contract that has
    already expired and dropped off the chain).

    ``ticker`` is the caller's own spelling of the symbol the chain was
    fetched for (BRKB, where Yahoo answers as BRK-B); without it the
    snapshot carries Yahoo's ``underlyingSymbol``.
    """
    try:
        result = json.loads(text)["optionChain"]["result"]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise MarketDataError(f"unrecognized Yahoo options response: {error}") from error
    if not result:
        raise MarketDataError("no options chain in Yahoo's response")
    chain = result[0]

    best_group, best_gap = None, None
    for group in chain.get("options") or []:
        group_date = _epoch_to_date(group.get("expirationDate"))
        if group_date is None:
            continue
        gap = abs((group_date - expiration).days)
        if best_gap is None or gap < best_gap:
            best_group, best_gap = group, gap
    if best_group is None or best_gap > 1:
        raise MarketDataError(
            f"no option chain group found for {chain.get('underlyingSymbol')} expiring {expiration.isoformat()}"
        )

    calls = [q for raw in best_group.get("calls") or [] if (q := _parse_option_contract(raw, "C")) is not None]
    puts = [q for raw in best_group.get("puts") or [] if (q := _parse_option_contract(raw, "P")) is not None]

    quote = chain.get("quote") or {}
    underlying_price = quote.get("regularMarketPrice")

    return OptionChainSnapshot(
        ticker=ticker.strip().upper() if ticker else str(chain.get("underlyingSymbol") or "").upper(),
        expiration=expiration,
        underlying_price=float(underlying_price) if isinstance(underlying_price, (int, float)) else None,
        underlying_time=_epoch_to_datetime(quote.get("regularMarketTime")),
        contracts=tuple(calls + puts),
    )


def get_fundamentals(
    tickers: Sequence[str],
    *,
    fetch: Callable[[Sequence[str]], str] | None = None,
    cache_path: str | None = None,
    max_age_days: int = 14,
    local_only: bool = False,
    force_refresh: bool = False,
    today: date | None = None,
) -> tuple[dict[str, Fundamentals], list[str]]:
    """``({TICKER: Fundamentals}, warnings)`` for ``tickers``, refreshing the
    local cache when an entry is missing or stale. Never raises.

    One batched network call covers every stale ticker. ``local_only`` skips
    the network entirely and returns whatever the cache holds (fresh or not).
    A fetch failure keeps the existing cache and adds one warning; tickers
    with no cache entry are simply absent from the result.

    ``fetch`` (symbols -> JSON text) and ``cache_path`` default to Yahoo and
    ``data/fundamentals_cache.json``; tests inject both.
    """
    path = cache_path or _FUNDAMENTALS_CACHE_PATH
    fetch = fetch or fetch_yahoo_quotes
    today = today or date.today()
    wanted = sorted({t.upper() for t in tickers if t})

    cache, load_warning = _load_fundamentals_cache(path)
    warnings: list[str] = [load_warning] if load_warning else []
    if local_only:
        return {t: cache[t] for t in wanted if t in cache}, warnings

    stale = [
        t for t in wanted if force_refresh or _fundamentals_stale(cache.get(t), today, max_age_days)
    ]
    if stale:
        try:
            quotes = parse_yahoo_quotes(fetch(stale))
            fresh: dict[str, Fundamentals] = {}
            for ticker in stale:
                row = quotes.get(yahoo_symbol(ticker))
                if not _quote_identifies_security(row):
                    continue  # nothing usable came back -- don't cache a blank
                fresh[ticker] = _fundamentals_from_quote(ticker, row, today)
            if fresh:
                cache.update(fresh)
                save_warning = _merge_fundamentals_cache(fresh, path)
                if save_warning:
                    warnings.append(save_warning)
        except MarketDataError as error:
            warnings.append(f"could not refresh fundamentals ({len(stale)} ticker(s)): {error}")

    return {t: cache[t] for t in wanted if t in cache}, warnings
