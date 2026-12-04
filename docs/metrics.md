# Metrics: capital, P/L, returns

`wheel/metrics.py` turns cycles into numbers. `cycle_metrics`, `portfolio_metrics`, `ticker_summary`, `portfolio_capital_series`, `realized_pl_series`, `weekly_ppd_series`, `periodic_pl_series`, `wheel_state_breakdown`, `dividends_by_cycle`, `lot_option_credit`, `net_adjusted_cost_basis`. Cash-flow series are in `wheel/cashflow.py`.

## Ground rules

- Every cash figure is already fee-net (broker `Amount`). Never subtract fees again.
- `None` means unknown, never 0 (`_safe_pct`, unpriced shares, missing basis).
- Rollups (ticker, portfolio, Combined) **recompute ratios from summed absolutes**; never average percentages.
- Stock P/L never enters premium or Wheel ROC figures.

## P/L components

| Field | Definition |
|---|---|
| `option_realized_pl` | every option leg's realized P/L (open cash net of all closing cash), hedges included |
| `wheel_core_realized_pl` / `hedge_realized_pl` | CSP + CC legs / everything else; the two addends of the above |
| `stock_realized_pl` | realized share P/L (0 for unknown-basis lots) |
| `net_realized_pl` | option + stock realized |
| `stock_unrealized_pl` | held lots marked to latest close; `None` if no shares or no price |
| `mark_to_market_pl` | realized + dividends + open options at cost to close (or expiry value if no quote) + unrealized stock |
| `wheel_option_realized_pl` | `option_realized_pl` over wheel cycles only; numerator for portfolio wheel ratios |

## Capital (daily timeline, `capital_timeline` / `portfolio_capital_series`)

- CSP: `strike x 100 x contracts`.
- Shares: cost basis. Covered call on tracked shares: nothing extra.
- Short call with no tracked shares: `strike x 100` proxy, flagged `capital_estimated` (`~` in the UI).
- Long option: debit paid, $0 after close.
- Paired spread portion: `|short - long strike| x 100 x min(paired, short remaining, long remaining)`.
- Days with nothing live are emitted as explicit zeros between active days (prevents fake ramps in charts).
- `CapitalPoint.idle_stock_basis` splits held shares into idle vs backing a call; the chart and the wheel-state donut both read it.

## Returns

| Metric | Formula | Notes |
|---|---|---|
| Wheel ROC (`roi_on_avg_wheel_pct`, `annualized_wheel_roc_pct`) | `option_realized_pl / time-weighted avg capital`, annualized | headline; zero-capital days excluded |
| `roi_pct` / `roi_on_peak_pct` | `net_realized_pl / initial` or `/ peak` | sensitivity view only |
| Net Option Yield | `option_realized_pl / initial_collateral` (+ annualized) | |
| Total Position ROI | `(option + stock realized + stock unrealized + dividends) / initial_collateral` | long-leg unrealized deliberately excluded (`long_leg_unrealized_pl` is always `None`) |
| Profit per day | wheel option P/L / calendar days | `weekly_ppd_series` final `cum_ppd` equals the tile |
| Win rate | wins / (wins + losses) over closed legs | open and exact break-even legs excluded |
| Open leg Ann. Yield | `net_premium / (strike x 100 x contracts) x 365 / contract_days` | `None` for long legs |

Portfolio ROC uses the portfolio's own capital timeline, not an average of cycle ROCs. Per-ticker ratios are `None` for a ticker that never wrote an option.

## Cost basis: four different numbers

| Metric | Stock cost | Option cash included |
|---|---|---|
| `basis_per_share` | raw assignment/purchase price (tax basis) | none |
| Breakeven column (`net_adjusted_cost_basis`) | lot raw basis | that lot's own `lot_option_credit` |
| Wheel Breakeven (`break_even_price`) | raw cost of all held shares | every option dollar, realized stock P/L, dividends |
| CC TO EXIT P&L if assigned | raw basis of covered shares | those shares' lot credit + new call |

`lot_option_credit`: a put roll chain ending in assignment goes to the lot(s) it created (matched on assignment day and strike); a short call's net cash is split evenly over all shares held when it opened (pre-history included; shares assigned the same day excluded). Expired/bought-back puts and long hedges stay wheel-level. No premium may be counted twice in any figure.

## Series (all zero-filled between first and last active bucket)

- `realized_pl_series(cycles)`: option legs dated at close, share lots at disposal. Also `pnl_series_wheel` for wheel cycles only.
- `weekly_ppd_series`: ISO weeks, `weekly_ppd` and `cum_ppd`.
- `periodic_pl_series(cycles, through, "week"|"month")`: `option_pl`, `stock_pl`, `total_realized_pl`. Realized flows only. User guide: [guides/periodic-pl.md](guides/periodic-pl.md).
- `cashflow.monthly_cashflow_series` / `weekly_cashflow_series` / `range_summary`: cash dated at `event_date` (settlement), not close. Credits, debits, fees, net. Not the same as realized P/L.
- Open wheel P/L (`api.open_wheel_pl_rows`): `option_mtm_pl + holding_mtm_pl = mark_to_market_pl`, each rounded first so the identity holds exactly. Computed in `_trade_log_entry`.
- Dividends attach to the cycle open on that ticker on the dividend date (`dividends_by_cycle`).

## Filtering (`Dashboard.build`)

- Ticker/date filters **rebuild cycles from the filtered transactions**, so every figure agrees. A buy-back whose open is outside the window becomes `unmatched_cash`.
- Status filter is applied after building; reconciliation is measured before it.
- **Capital is the exception:** `capital_cycles` are built without the `start` filter, then cropped to `since` for display, so positions opened before the window show their true capital on day one. `end` is a real cutoff.
- `capital_through` extends to the latest Positions snapshot date when the view reaches the latest transaction.
- `ticker_summary` iterates the union of P&L and capital tickers.
- Filter-independent payload parts (Trade Log, open positions, hedges, candidates, net worth, benchmark) ignore filters entirely.

## Changing metrics

- Write the formula and units in the docstring; add a hand-computed test in `tests/test_metrics.py`.
- If a figure appears in Combined, update the matching `_combine_*` in `wheel/accounts.py` to recompute from absolutes.
- Update the tooltip text (see [frontend.md](frontend.md)) so the shown formula matches the code.
