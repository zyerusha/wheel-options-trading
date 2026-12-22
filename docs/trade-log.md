# Trade Log: one wheel in detail

`trade_log` payload key. **Filter-independent**: one entry per cycle over its whole history. It is also the source of truth for per-wheel figures other surfaces copy (breakevens, profit target, CC TO EXIT, open wheel P/L).

## Build

- `Dashboard._build_trade_log(current_prices)` -> `{"wheels": [...]}`, one `_trade_log_entry(cycle, ...)` per cycle.
- Option rows come from the engine's own legs and closes (`_trade_log_engine_rows`), exact even when one cycle closes and the next opens the same day. Share and dividend rows are filtered from raw transactions by underlying + date span (`_trade_log_raw_row`); renamed tickers are accepted via the engine's `_ticker_alias` (`also_tickers`).
- Untracked shares (broker holds more than the engine's lots trace): `Dashboard._untracked_shares_by_cycle` and `_untracked_cost_per_share` (broker average cost). They count toward phase, cost basis, break-even and Profit Target (its breakeven input included), but not the per-lot Breakeven column or mark-to-market.
- Cached per price refresh (`_refresh_price_marked`); rebuilt when prices refresh.

## Per-wheel fields (main ones)

- Metrics from `cycle_metrics` (cached in `_cycle_metrics_cache`; full-history wheels only).
- `break_even_price` (Wheel Breakeven), per-lot `net_adjusted_cost_basis`, `running_break_even` per ledger row (last whole-share row pinned to `break_even_price`).
- `wheel_phase`: `"cc"` (holding shares) / `"csp"` (no shares) / `None`.
- Profit Target (`wheel/profittarget.py`, one result per wheel): `profit_target` = max(cost basis, breakeven, wheel breakeven, resistance top) x 1.02, rounded up to $0.50; `minimum_exit` = the same without resistance.
  - All costs cover the same shares: with untracked shares, breakeven is spread over them at the broker's average cost less their option cash (`breakeven_over_same_shares`). The Breakeven column still covers tracked shares only.
  - Resistance (`nearest_resistance`): the nearest meaningful zone (score at least `ccexit.MIN_RESISTANCE_SCORE`) above or around the last completed daily close whose own target (top x 1.02) that close hasn't reached, with no distance limit, so the target rises as each zone is cleared. Among zones at the same distance, the strongest wins. Bars dated today are ignored. None: left out, with the reason in the tooltip. The tooltip also shows the next meaningful zone above it (`Resistance.next_zone`) as information; it never moves the target.
  - `profit_target_status`: `no_shares`, `unknown_cost`, `no_price`, `reached`, `past_minimum`, `losing`, `on_the_way`; `profit_target_tone`: `good` past the minimum exit unless `mark_to_market_pl` is negative, `bad` below it with a negative one, else none.
  - `profit_target_next_step` restates CC TO EXIT's result. Ledger rows carry `running_minimum_exit` (last share-holding row = `minimum_exit`), never a resistance-based figure.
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
