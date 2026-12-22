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
| `option_realized_pl` | every option leg's realized P/L (open cash net of all closing cash), spreads and hedges included |
| `wheel_core_realized_pl` / `spread_realized_pl` / `hedge_realized_pl` | the three option books' realized P/L; they add up to the above |
| `option_books` | `{wheel, spread, hedge: {premium_sold, premium_sold_before_fees, bought_back, longs_bought, longs_sold, fees, realized_pl, open_premium, open_pl}}` (`metrics.option_books`). A leg paired into a spread is `spread`; otherwise a CSP or covered call is `wheel`; anything else is `hedge`. Per book: `realized_pl = premium_sold + bought_back + longs_bought + longs_sold - open_premium`. Wheel premium is never mixed with spread or hedge P/L |
| `gross_premium_received` / `premium_sold_before_fees` | every sell-to-open's cash after / before its own commission and fees, all books (UI: "Premium sold (after fees)") |
| `fees` / `total_fees_commissions` | every commission and fee: option legs' opening and closing fees, each share purchase's (`ShareLot.fees`) and each sale's, the sale's split over the lots it took. The account figure is the sum of every wheel's |
| `stock_realized_pl` | realized share P/L (0 for unknown-basis lots) |
| `net_realized_pl` | option + stock realized |
| `stock_unrealized_pl` | held lots marked to latest close; `None` if no shares or no price |
| `mark_to_market_pl` | realized + dividends + open options at cost to close + unrealized stock. Each open leg is priced at its last traded price from the newer of the latest Positions file and the live option chain (`Dashboard._option_mark_prices`, `api.newest_option_marks`); a leg neither prices falls back to expiry value (its whole premium) and `open_option_pl_marked` is false ("est." in the UI) |
| `wheel_option_realized_pl` | `option_realized_pl` over wheel cycles only; numerator for portfolio wheel ratios |
| `open_option_marks_as_of` / `open_option_legs_stale` / `open_option_legs_unpriced` | per wheel (`api.open_option_mark_status`): the oldest price date among its open legs, how many prices predate the latest completed session (`marketdata.latest_completed_session`), and how many legs have no price (valued at their whole premium). Shown under the Mark-to-market tile so a stale or estimated value is never presented as current |

The account's `mark_to_market_pl` is the sum of every wheel's own cent figure (`PortfolioMetrics.mark_to_market_cents`), so it equals the sum of the Trade Log's wheels exactly. Other account totals add the exact values and round once, so they can differ from the sum of the rounded wheel figures by a cent.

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
| Total Position ROI | `(option realized + open options + stock realized + stock unrealized + dividends) / initial_collateral` | same money as `mark_to_market_pl`; every open option counts, long hedges included, at its current mark. Changed December 20, 2026: open options used to be left out |
| Profit per day | wheel option P/L / wheel-open days (a day counts once if any wheel was open; first and last day both count; days with no wheel open are left out) | `weekly_ppd_series` final `cum_ppd` equals the tile |
| Win rate | wins / (wins + losses) over closed legs | open and exact break-even legs excluded |
| P&L per day held | closed legs' P/L / Σ max(1, days held) | a same-day round trip counts as one day |
| Roll rate | closed short legs closed by a roll / closed short legs | |
| Avg days in trade | mean of max(1, days held) over closed legs | |
| Open leg Ann. Yield | `net_premium / (strike x 100 x contracts) x 365 / contract_days` | `None` for long legs |

Portfolio ROC uses the portfolio's own capital timeline, not an average of cycle ROCs. Per-ticker ratios are `None` for a ticker that never wrote an option.

## Cost basis: four different numbers

| Metric | Stock cost | Option cash included |
|---|---|---|
| `basis_per_share` | the purchase row's own cash `Amount` per share, so its commission and fees are included (tax basis); an assignment with no share row uses the strike | none |
| Breakeven column (`net_adjusted_cost_basis`) | lot raw basis | that lot's own `lot_option_credit` |
| Wheel Breakeven, cash-flow (`break_even_price`) | raw cost of all held shares (untracked shares at the broker's average cost) | every option dollar, open options counted as if they expire worthless (whole premium kept), realized stock P/L, dividends |
| Liquidation break-even (`liquidation_break_even_price`) | cost of held lots with a known cost (the shares `stock_unrealized_pl` marks) | option realized P/L + open options at their current mark (`option_open_pl`) + realized stock P/L + dividends. `(price - liquidation_break_even_price) x liquidation_break_even_shares = mark_to_market_pl`. An estimate when `open_option_pl_marked` is false; equal to the cash-flow figure when every open option is unpriced |
| CC TO EXIT P&L if assigned | raw basis of covered shares | those shares' lot credit + new call |

`lot_option_credit`: a put roll chain ending in assignment goes to the lot(s) it created (matched on assignment day and strike); a short call's net cash is split evenly over all shares held when it opened (pre-history included; shares assigned the same day excluded). Expired/bought-back puts and long hedges stay wheel-level. No premium may be counted twice in any figure.

## Series (all zero-filled between first and last active bucket)

- `realized_pl_series(cycles)`: option legs dated at close, share lots at disposal. Also `pnl_series_wheel` for wheel cycles only.
- `pnlhistory.pnl_history` (payload `pnl_history`, the Cumulative Wheel P/L chart): per date, cumulative option P/L realized (also split by book: wheel / hedge / spread, with `option_realized_book_rounding` for the cent the separately rounded books can miss), stock P/L realized, dividends, stock P/L unrealized (shares held that day x that day's close - their FIFO lot cost; lots with no known cost left out, as in `stock_unrealized_pl`), and `total_pl` = their sum. A final `today` point is the portfolio's `mark_to_market_pl` exactly, its parts, open option P/L (today only: no past option prices; also by book) and a `rounding_adjustment`. Government money-market funds in `marketdata.STABLE_NAV_FUNDS` (SPAXX, FDRXX) are valued at their fixed $1.00 share price on dates with no fetched close and listed in `fixed_price_tickers`. Any other held ticker with no close within 4 days is listed in `unpriced_tickers` and warned about, never valued at a stale price. Combined view: `combine_pnl_history`.
- `weekly_ppd_series`: ISO weeks, `weekly_ppd` and `cum_ppd`.
- `periodic_pl_series(cycles, through, "week"|"month")`: `option_pl`, `stock_pl`, `total_realized_pl`. Realized flows only. User guide: [guides/periodic-pl.md](guides/periodic-pl.md).
- `cashflow.monthly_cashflow_series` / `weekly_cashflow_series` / `range_summary`: cash dated at `event_date` (settlement), not close. Credits, debits, fees, net. Not the same as realized P/L.
- Open wheel P/L (`api.open_wheel_pl_rows`): `option_mtm_pl + holding_mtm_pl = mark_to_market_pl`, each rounded first so the identity holds exactly. Computed in `_trade_log_entry`.
- Dividends (`metrics.dividend_allocations_by_cycle`, summed by `dividends_by_cycle`; the Trade Log lists the same rows, each showing the wheel's part, with the split in its tooltip):
  - **Which wheel**, by payment date: the cycle open on that ticker that day, else the latest cycle that held shares and closed at most `DIVIDEND_PAYMENT_LAG_DAYS` (45) days earlier, if no later cycle had started. No such cycle: the payment reaches no wheel and stays in the account's cash flow only.
  - **How much**, by ex-date: Yahoo's dividend history (`marketdata.get_dividend_history`, ex-date and cash per share, cached in `data/dividend_history_cache.json`, refreshed weekly). The latest ex-date at most `DIVIDEND_EX_DATE_LOOKBACK_DAYS` (45) before the payment is the one it pays. The wheel gets `payment x its shares at the close before the ex-date / shares paid on` (shares paid on = the day's payment / cash per share), all of it within `DIVIDEND_SHARE_MATCH_TOLERANCE` (3%, Yahoo rounds the per-share amount), nothing if it held no shares then. The rest was paid on shares held outside the wheel.
  - A wheel's shares on a date: lots bought or assigned by then and not yet sold, plus pre-history shares until the day they were sold, plus an open wheel's untracked shares (the broker's shares beyond the history).
  - No ex-date within 45 days (no history for the ticker, or a gap in it, as with PBR in early 2025): the payment goes to the wheel whole.
  - ADR depositary fees and foreign tax withheld (`cashflow.ticker_charge_transactions`, "Dividend tax/fee" rows) posted the same day as a dividend are split the same way; on their own they go whole.
- A dividend `REINVESTMENT` row is a share purchase (`parser.classify_action` → `BUY_STOCK`): it creates a lot at the row's own cost; the dividend that paid for it is still income.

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
