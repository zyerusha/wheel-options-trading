# Architecture

Local, stdlib-only Python server plus a vanilla JS single page. Reads Fidelity CSV exports, rebuilds every wheel from transactions, and serves one JSON payload per account.

## Layers

```
Fidelity CSVs (data/, data/<account>/)
  -> parser.py / positions.py / closed_lots.py      ingest           (ingest.md)
  -> engine.py  build_cycles                         cycles           (engine.md)
  -> metrics.py, cashflow.py, benchmark.py           numbers          (metrics.md, net-worth-benchmark.md)
  -> ccexit / cspentry / pricezones / optionsmath    recommendations  (strike-recommendations.md)
     + marketdata.py (Yahoo, cached)                 market inputs    (market-data.md)
  -> api.py  Dashboard.build(Filters)                one account's payload
  -> accounts.py  AccountRegistry                    per-account + Combined (accounts.md)
  -> serve.py  HTTP routes                           JSON + static files
  -> static/app.js (+ spreads.js, spreadscanner.js)  display only     (frontend.md)
```

Credit Spreads is a parallel slice: `creditspreads.py`, `spreadscanner.py`, `spreadscanservice.py` ([credit-spreads.md](credit-spreads.md)).

## `Dashboard` (`wheel/api.py`)

One instance per account; reused for the server's lifetime.

- `__init__`: parse exports, `build_cycles` over all transactions (`all_cycles`), load snapshots, build net worth and benchmark (filter-independent).
- `build(filters)`: per request.
  1. Rebuild cycles from filtered transactions (P&L view) and from start-unfiltered ones (capital view). See [metrics.md](metrics.md#filtering-dashboardbuild).
  2. `_refresh_price_marked()`: when live prices refresh (15 s TTL), rebuild the price-dependent, filter-independent caches: `_trade_log`, `_open_hedges`, `_open_positions`, `_cc_candidates`, `_csp_candidates`, `_csp_to_enter`, `_wheel_return`.
  3. Assemble the payload.
- `build_credit_spreads(...)`: the Credit Spreads payload.

`api.py` also holds payload shaping (`_cycle_payload`, `_trade_log_entry`, `_open_position_row`, `_cc_exit_payload`, `_csp_to_enter_payload`), CSP star scoring, and `Filters`. Domain logic for new features goes in its own module; `api.py` only calls it.

## `/api/dashboard` payload (top-level keys)

| Filter-dependent | Filter-independent |
|---|---|
| `meta`, `portfolio`, `insights`, `cycles`, `tickers`, `capital_series`, `pnl_series`, `pnl_series_wheel`, `ppd_series`, `cash_flow`, `period_pl`, `wheel_state`, `reconciliation` | `net_worth`, `benchmark` / `benchmarks`, `wheel_return`, `trade_log`, `open_hedges`, `wheel_targets`, `open_wheel_pl`, `open_positions`, `cc_candidates`, `csp_candidates`, `csp_candidate_history`, `csp_to_enter`, `earnings_in_view`, `assignment_risk`, `expiration_calendar`, `recent_closes`, `workflow` |

Registry adds `realized_gains` (closed lots). Every key needs a Combined rule in `accounts.py`.

## Server (`wheel/serve.py`)

- `ThreadingHTTPServer`; `python -m wheel.serve [--csv ...] [--port 8765] [--host] [--no-browser] [--hosted ...]`.
- GET: static files (explicit list), `/api/dashboard`, `/api/spreads`, `/api/spreads/opportunities`, `/api/health`, `/api/datasets`, `/api/accounts`, `/api/config`, `/api/export/{cycles,tickers,trade-log,closed-lots}.csv`.
- POST: `/api/upload` (headers `X-Filename`, `X-Account`, `X-Keep-Current`), `/api/select`, `/api/config`, `/api/spreads/scan`.
- `Workspace` = `base_dir` + `DashboardState` (default account's active files, rebuilt when file mtimes change) + `AccountRegistry`. Each request calls `_sync_registry()`.
- Hosted mode (`WHEEL_MODE=hosted`, `wheel/sessions.py`): one Workspace per `wheel_session` cookie under `DATA_DIR/sessions`, quotas and TTL (`WHEEL_SESSION_*`), all data lost on restart. Docker files: `Dockerfile`, `docker-compose*.yml`, `docker-entrypoint.sh`.
- `wheel/paths.py`: `DATA_DIR` (`WHEEL_DATA_DIR` or `<repo>/data`), `DISCOVERY_DIRS`. All writes go to `DATA_DIR`.

## Data directory

| Path | Written by | Purpose |
|---|---|---|
| `*.csv`, `<account>/*.csv` | user | exports |
| `accounts.json`, `earnings.json`, `fundamentals.json` | user | config / overrides |
| `config.json` | frontend via `ui_config.py` | remembered UI state |
| `prices/`, `spy_daily_closes.csv`, `fundamentals_cache.json`, `option_expirations_cache.json`, `spread_universe_cache.json` | marketdata / spreads | caches |
| `spread_recommendations.json` | `spreadjournal.py` | spread track record |

## Cross-cutting conventions

- **One implementation per figure.** Each number is computed once in Python; every table, card and tooltip copies it. (CC TO EXIT, CSP TO ENTER, Greeks, lot option credit, wheel breakeven.)
- **Frontend displays only.** No business math, rounding or fallback values in JS.
- **`None` = unknown.** Never substitute 0, a stale value or an approximation; show a reason.
- **Ambiguous data: leave unmatched and warn**, never guess.
- **Rollups recompute from absolutes**, never average percentages.
- **Broker `Amount` is fee-net truth**; never recompute cash or subtract fees twice.
- **Filter-independent views ignore filters**; capital crops `start` for display only.
- User-facing text: plain English for a 21-year-old with basic options experience; no em dashes or `--` in UI strings; no leading `+` on positive numbers.
- Project rules that must not drift are listed in the root `CLAUDE.md` ("Project conventions").
