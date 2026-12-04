# Testing

```bash
python -m unittest discover -s .
python -m unittest tests.test_ccexit          # one module
```

stdlib `unittest`, one `tests/test_<module>.py` per area. No conftest; shared helpers are imported from other test modules:

- `tests.test_engine.tx(day, action, symbol, contracts, price, amount, ...)`: build a `Transaction` (used by 14+ files).
- `tests.test_trade_log._trade_log`, `_option_row`.
- `tests.test_hosted_mode.HostedModeTestCase`.
- Helpers in `tests.test_creditspreads`.

## Rules

- **No network.** Patch `wheel.marketdata` getters / `fetch_yahoo_option_chain`, or inject `fetch` / `cache_path`.
- Pure modules (`creditspreads`, `spreadscanner`, `pricezones`, `optionsmath`) take `today` / `now` as arguments; pass fixed values.
- Test intended behaviour with hand-computed expected values, not whatever the code returns.
- Some tests need real exports from `data/` and skip without them (`test_integration.py` via `available_exports()`, `test_closed_lots.py`, `test_data_loading.py`, `test_capital_overlay.py`, `test_open_wheel_pl.py`). `TestEveryExport` runs shared invariants over every export present.
- Playwright UI tests (`test_tooltip_layout.py`, `test_open_spreads_card.py`) skip without Playwright/Chromium.

## Integration invariants (`test_integration.py`)

Re-derived from the CSVs with independent arithmetic: every row parsed, every priced row reconciles to `Amount ($)`, model cash equals file cash, zero closes with no matching lot, no position survives its own expiry, per-ticker option cash matches. Any engine or parser change must keep these passing.

## Which test file for which area

| Area | Tests |
|---|---|
| ingest | `test_parser`, `test_merge`, `test_positions`, `test_closed_lots` |
| engine | `test_engine`, `test_integration`, `test_spcx_reconciliation` (one real wheel frozen end to end) |
| performance / determinism | `test_data_loading` (fetch counts, no extra work), `test_stable_row_order` (no set-order dependence) |
| metrics | `test_metrics`, `test_cashflow`, `test_periodic_pl`, `test_ppd_series`, `test_open_wheel_pl` |
| benchmark / net worth | `test_benchmark` |
| accounts | `test_accounts`, `test_multi_account_export`, `test_workspace` |
| strike recommendations | `test_ccexit`, `test_cspentry`, `test_resistance`, `test_optionsmath` |
| planner | `test_open_positions`, `test_cc_candidates`, `test_csp_candidates`, `test_open_hedges`, `test_assignment_risk`, `test_expiration_calendar`, `test_workflow`, `test_earnings_in_view` |
| trade log | `test_trade_log`, `test_directional_card`, `test_insights` |
| server / API | `test_api`, `test_serve`, `test_serve_port_bind`, `test_hosted_mode`, `test_workspace` (tenant isolation), `test_export` |
| market data | `test_marketdata`, `test_marketdata_symbols_and_caches` |
| credit spreads | `test_creditspreads`, `test_spreadscanner`, `test_open_spreads_card` |
| frontend | `test_tooltip_layout`, `test_capital_overlay` (`splitAccountValue`) |
