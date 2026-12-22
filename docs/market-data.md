# Market data and options math

All network access is Yahoo Finance over stdlib `urllib` in `wheel/marketdata.py` (plus the scanner's provider and universe sources, see [credit-spreads.md](credit-spreads.md)).

## Fetchers and caches

| Function | Returns | Cache |
|---|---|---|
| `get_price_series(ticker, ..., local_only, require_ranges)` | daily `PricePoint`s (close, high, low, volume) | `data/prices/<TICKER>.csv` (SPY: `data/spy_daily_closes.csv`), stale once a newer session has closed (default `max_age_days=0`) or when its last bar was written before that day's close; in-process memo per session |
| `get_last_prices(tickers)` | live prices, one batched call | memory only (`_LIVE_PRICE_TTL_SECONDS` = 15 in `api.py`) |
| `get_fundamentals(...)` | market cap, 10-day volume, security type, next earnings | `data/fundamentals_cache.json`, 14 days (earnings in the past: retry daily) |
| `get_option_expirations(...)` | listed expirations (`has_weekly_options`) | `data/option_expirations_cache.json`, 21 days |
| `fetch_yahoo_option_chain` + `parse_yahoo_option_chain` | `OptionChainSnapshot` of `OptionContractQuote`s (bid, ask, IV, OI, volume) | memory only (`Dashboard._option_chains`, keyed by ticker and date) |

Helpers: `price_on_or_before` (weekend/holiday -> prior close), `yahoo_symbol`, `stable_nav` (fixed $1.00 price of a listed government money-market fund, since Yahoo keeps only about a month of closes; off if any fetched close differs).

Overrides: `data/earnings.json` and `data/fundamentals.json` (`wheel/reference.py` `load_earnings`, `load_fundamentals`) win per field over fetched data. `reference.SECTOR` is a hand-maintained map; unmapped = `None`, never guessed.

## Fail-soft contract

- Public getters never raise. A failed refresh keeps the stale cache and adds a warning; no cache = empty result + warning (`meta.market_data_warnings`).
- One ticker failing never affects another.
- `local_only=True` never touches the network.
- Missing market data produces `None` / an UNVERIFIED or NO QUALIFYING result with a reason. Never a stale, zero, or invented value.

## Market clock

- "Has today's session closed?" is decided on US/Eastern wall time (`_eastern_now`, `_to_eastern`: UTC with the US daylight-saving rule, since the project is stdlib-only and Windows has no tz database), never the machine's local clock. Close = 4pm Eastern (`_MARKET_CLOSE_EASTERN_HOUR`). `latest_completed_session()` is the newest session whose close is final.
- A cache whose last bar was written before that bar's 4pm Eastern close holds an intraday price (`_cache_ends_mid_session`, judged from the file's write time) and is refetched once that session has closed. Until Dec 2026 such a bar was treated as that day's close until a later session made the file stale (108 cache files ended on one; AVAV Dec 18: written 3:28pm Eastern, $136.695 cached, $137.33 real close).
- Market holidays are not modelled: at worst one redundant fetch per holiday per process.

## Two clocks in a chain

Stock price in a chain response is real-time; bids/asks are ~15 min delayed and carry no timestamp. `OptionChainSnapshot.options_as_of` (newest trade on any contract) is the option prices' time everywhere: quote labels, freshness, "Prices as of". Delta and distance-to-strike use the live stock price on purpose. A note shows when the stock price is >= 2 min newer (`PRICE_LEAD_NOTE_MINUTES`).

## Where Dashboard calls it

`Dashboard._current_prices` (TTL cache; also fills `_prev_closes`), `_price_stats` (30-day vol, 52-week position), `_fundamentals` (fetch then overlay), `_option_expirations`, `_option_chains`, `_cc_exit_chains`, `_daily_bars`, `_directional_chain_quotes`. `AccountRegistry._prefetch_market_data` and `api.prefetch_option_chains` batch fetches across accounts.

## Options math

- `wheel/optionsmath.py`: `black_scholes_price`, `black_scholes_greeks` -> `Greeks`, `bid_ask_mid` (rejects missing, zero-ask, crossed quotes), `pick_expiration`, `intrinsic_value_per_share`, `probability_finish_above`. European, no dividends. Risk-free rate is the fixed `DIRECTIONAL_RISK_FREE_RATE_ASSUMPTION = 0.045` in `api.py`. No quote or no IV -> every Greek `None` with `greeks_unavailable_reason`. Reuse this module; never add a second Greeks implementation.
- `wheel/statmath.py`: `time_weighted_average`, `safe_pct`, `roi_and_annualized`, `DAYS_PER_YEAR`. Imports nothing from `wheel.*` (avoids cycles).
- `wheel/pricezones.py`: support/resistance zones, pure; see [strike-recommendations.md](strike-recommendations.md).

## Testing

Tests patch `wheel.marketdata.get_price_series` / `get_last_prices` / `get_fundamentals` / `get_option_expirations` / `fetch_yahoo_option_chain`, or inject `fetch` / `cache_path`. Never hit the network in a test. See `tests/test_marketdata*.py`, `tests/test_optionsmath.py`.
