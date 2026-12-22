# Credit Spreads tab

Bull put / bear call spreads: managing the ones you hold (from the ledger) and finding new ones (market-wide scanner). Separate from the Wheel tabs: its own endpoints, its own chain fetching for scans.

User guides: [guides/open-spreads.md](guides/open-spreads.md), [guides/spread-opportunities.md](guides/spread-opportunities.md).

## Modules

| Module | Role | Pure? |
|---|---|---|
| `wheel/creditspreads.py` | all spread math, open-spread management, recommendations, performance | yes (callers pass `today` / `now`) |
| `wheel/spreadscanner.py` | scanner rules: screen, construct, score, rate, rank, statuses shown on the page | yes |
| `wheel/spreadscanservice.py` | runs a scan in a background thread; `ScanDataProvider` protocol, `YahooScanProvider` | no |
| `wheel/spreaduniverse.py` | ticker universe (S&P 500, Nasdaq-100, largest 1,000 US companies as a Russell 1000 stand-in, sector ETFs), cached 7 days | no |
| `wheel/spreadjournal.py` | track record of recommended spreads | file I/O |
| `wheel/static/spreads.js` | status, Strategy settings, Tracked tickers, Check a spread, Open spreads, Recommendations, Performance | display only |
| `wheel/static/spreadscanner.js` | Spread opportunities card and its sub-cards | display only |

## Endpoints and flow

- `GET /api/spreads` (account, start, end, `SpreadSettings` params, optional `check_*`): `AccountRegistry.build_credit_spreads` -> `Dashboard.build_credit_spreads`. Keys: `settings`, `scan`, `recommendations`, `check`, `open_spreads`, `closed_spreads`, `performance`, `warnings`, ... JS: `loadSpreads` -> `renderSpreads`.
- `GET /api/spreads/opportunities` (account, `ScannerSettings` params + management keys): `SPREAD_SCANNER.view(...)`. Re-ranks the in-memory snapshot per request; **no network**. JS: `loadSpreadScanner` -> `renderScanner`.
- `POST /api/spreads/scan?mode=full|refresh`: `SPREAD_SCANNER.start`. JS: `startScan`.

Key `creditspreads` functions: `evaluate_spread`, `scan_chain`, `recommend`, `executable_open_credit` / `executable_close_debit`, `probability_of_profit`, `credit_pct_of_width`, `credit_spread_positions`, `manage_spread` -> `Guidance`, `spread_conditions`, `check_close_quote`, `classify_exit`, `performance`, and `*_payload` builders.

Key `spreadscanner` functions: `ScannerSettings` (`scan_key` = settings needing a new download), `screen_underlying`, `construct_spreads`, `score_spread`, `hard_filter_failure`, `rank_opportunities`, `list_order_key`, `quote_status`, `rating_reason`, `limit_checks`, `opportunity_payload`.

## Scan stages (`run_scan`)

1. Universe (`get_universe`, never raises, cache fallback).
2. Stock screen from batched quotes (no option data).
3. Chains for ETFs plus the `max_stocks` most active stocks that passed.
4. Rank: filters and scores apply at **view time**, so changing a filter needs no download.
5. Verify: re-download the top candidates' chains; a failed chain drops its spreads. `mode=refresh` runs only this (`verify_top`).

One process-wide `ScanService`; one scan at a time; cooldowns (`FULL_SCAN_COOLDOWN_SECONDS`, `REFRESH_COOLDOWN_SECONDS`). Result is an immutable `ScanSnapshot` kept in memory (lost on restart). An exception sets the status error and keeps the previous snapshot.

## Rules

- Frontend only displays. Credit, P/L, delta, score, rating, quote word, attention list, risk impact are all computed in Python.
- Spread math lives only in `creditspreads.py`; the scanner imports it. Score/rating/penalty constants live only at the top of `spreadscanner.py` (shown on the page).
- Defaults live only in the `SpreadSettings` / `ScannerSettings` dataclasses. User changes persist in `data/config.json` (`creditSpreads`, `creditSpreadScanner`), sanitized in `app.js`.
- **Quote time** is the option prices' own time (`OptionChainSnapshot.options_as_of`), never fetch time or the stock's quote time. creditspreads: FRESH <= 20 min, else STALE/UNKNOWN. Scanner: LIVE (realtime provider only), DELAYED, CACHED, STALE; only LIVE/DELAYED are actionable or journaled.
- Executable prices (bid/ask) drive metrics; the midpoint is always called an estimate. Missing data earns no score credit.
- Chance of profit uses the short leg's IV at the breakeven, only when that IV reprices the quote within 35% (or $0.10); otherwise POP and expected value are unavailable and the spread is rejected. Expected value = POP x max profit - (1 - POP) x max loss - four legs of fees. It reflects market pricing, not an edge.
- Rating caps: old quotes, earnings inside the trade or no EV -> max Watch; low POP/return, thin liquidity or poor EV -> max Good.
- List order (`list_order_key`): rating, inside preferred DTE range, score, EV, return on risk. The preferred range never rejects or scores.
- `min_credit_width_pct` (default 25, 0 = off) is a hard filter separate from minimum return on risk.
- The broker ledger is the only truth for positions and outcomes. The journal (`data/spread_recommendations.json`) stores first-seen pricing only; outcomes are derived from the ledger when read (closing price only). One-leg-assigned spreads are excluded from P/L.
- Open spreads always show regardless of date range; closed spreads filter by close date.
- `/api/spreads` uses the shared `Dashboard._option_chains` cache, but its warnings are stripped from the Wheel tab's `_price_warnings`. The scanner never uses `_option_chains`.
- **Payload versioning:** change a payload field -> bump `API_VERSION` (creditspreads.py) with `SPREADS_API_VERSION` (spreads.js), or `SCANNER_API_VERSION` with its JS twin. A mismatch tells the user to restart the server.

## Known data limits

Yahoo has no real-time option quotes, no IV history (no IV rank), no broker probabilities, no calendar beyond earnings. Each shows as unavailable. A better feed = a new `ScanDataProvider`.

## Tests

`tests/test_creditspreads.py`, `tests/test_spreadscanner.py` (also service, journal, universe), `tests/test_open_spreads_card.py` (Playwright; skips without it).
