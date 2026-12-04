# Trade Log: one wheel in detail

`trade_log` payload key. **Filter-independent**: one entry per cycle over its whole history. It is also the source of truth for per-wheel figures other surfaces copy (breakevens, profit target, CC TO EXIT, open wheel P/L).

## Build

- `Dashboard._build_trade_log(current_prices)` -> `{"wheels": [...]}`, one `_trade_log_entry(cycle, ...)` per cycle.
- Option rows come from the engine's own legs and closes (`_trade_log_engine_rows`), exact even when one cycle closes and the next opens the same day. Share and dividend rows are filtered from raw transactions by underlying + date span (`_trade_log_raw_row`); renamed tickers are accepted via the engine's `_ticker_alias` (`also_tickers`).
- Untracked shares (broker holds more than the engine's lots trace): `Dashboard._untracked_shares_by_cycle` and `_untracked_cost_per_share` (broker average cost). They count toward phase, cost basis, break-even and Profit Target, but not per-lot breakeven or mark-to-market.
- Cached per price refresh (`_refresh_price_marked`); rebuilt when prices refresh.

## Per-wheel fields (main ones)

- Metrics from `cycle_metrics` (cached in `_cycle_metrics_cache`).
- `break_even_price` (Wheel Breakeven), per-lot `net_adjusted_cost_basis`, `running_break_even` per ledger row (last whole-share row pinned to `break_even_price`).
- `wheel_phase`: `"cc"` (holding shares) / `"csp"` (no shares) / `None`.
- `profit_target` = max(cost basis, breakeven, wheel breakeven) x (1 + `PROFIT_TARGET_CUSHION_PCT`/100), rounded up to $0.50; fixed, does not move with price.
- CC TO EXIT fields (see [strike-recommendations.md](strike-recommendations.md)).
- `option_mtm_pl`, `holding_mtm_pl`, `mark_to_market_pl` (Open wheel P/L chart via `open_wheel_pl_rows`).
- `ppd_series` (wheel cycles only), insights (`insights.wheel_insights`), directional card.
- Ledger rows carry `type_code` (CSP/CC/LP/LC pill), settled/open-long/synthetic flags.

## Directional card

`_build_directional_card` attaches whenever the cycle has any long leg (wheels with hedges too). Per-leg `_directional_leg_row`: cost, mark, P&L, Greeks (model-derived, [market-data.md](market-data.md)), breakeven, max loss. Position totals sum only additive figures (cost, value, P&L, delta exposure, capital), never a blended strike/DTE/breakeven. Management settings are frontend state (`renderDirectionalManagement`).

## Insights (`wheel/insights.py`)

Plain rules, no model or network: `{"strengths": [...], "improvements": [...]}`. `wheel_insights` (<= 2 strengths, <= 3 improvements by dollar impact) and `portfolio_insights` (Dashboard; reads only already-built payload dicts, never re-derives). Whole-account XIRR vs SPY is deliberately not an insight; the wheel-only `wheel_return` is.

## Frontend

`renderTradeLog` in `app.js`: stage ring, insights, hedge card, bridge, PPD, summary, timeline, ledger table, Break-even over time chart. Navigation: `openTradeLogForWheel` / `wheelLink` set `state.tradeLogCycleId` and switch tabs.

## Export

`GET /api/export/trade-log.csv` (`exporter.flatten_trade_log`), one row per ledger line.

## Tests

`tests/test_trade_log.py` (helpers `_trade_log`, `_option_row` reused elsewhere), `test_directional_card.py`, `test_insights.py`, `test_open_wheel_pl.py`.
