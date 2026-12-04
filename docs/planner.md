# Planner tab: open positions and what to do next

Forward-looking, **filter-independent** views built from all cycles and the Trade Log. Domain logic lives in its own module; `api.py` / `accounts.py` only call it and thread results into the payload.

| Card | Payload key | Builder | Frontend |
|---|---|---|---|
| Earnings in view | `earnings_in_view` | `Dashboard._build_earnings_in_view` | `renderEarningsInView` |
| Assignment risk | `assignment_risk` | `wheel/assignment.py` `assignment_risk` | `renderAssignmentRisk` |
| Workflow buckets | `workflow` | `wheel/workflow.py` `classify_open_legs` | `renderWorkflow` |
| Open option positions | `open_positions` | `Dashboard._build_open_positions` / `_open_position_row` (+ legless rows in `build`) | `renderOpenPositions`, `renderRecommendedBtc` |
| Covered-call candidates | `cc_candidates` | `Dashboard._build_cc_candidates` | `renderCcCandidates` |
| Cash for CSPs + CSP candidates | `csp_candidates`, `csp_candidate_history` | `Dashboard._build_csp_candidates`, `csp_candidate_row`, `csp_star_score` | `renderCspCash`, `renderCspCandidates` |
| Expiration calendar | `expiration_calendar`, `recent_closes` | `wheel/expiration.py` `expiration_calendar` | `renderExpirationCalendar` |

Dashboard-tab banners built the same way: `open_hedges` (`_build_open_hedges`, `renderHedgeBanner`) and `wheel_targets` (`_build_wheel_targets_banner`, `renderWheelTargets`).

## Open option positions

One row per open option leg (short CSP/CC or any long), plus a legless row for each open wheel or shares-only holding. Key fields:

- `type` CSP / CC / LP / LC; `side`; `signed_contracts` (negative = short).
- `net_premium` = `leg.open_premium` (credit +, debit -).
- `breakeven` (this contract) vs `wheel_breakeven` (the whole cycle's `break_even_price` from the Trade Log). Both cells are coloured by whether the **whole wheel** is in profit (`last_close` vs `wheel_breakeven`).
- `moneyness_pct` (+ = OTM), `annualized_yield_pct` (see [metrics.md](metrics.md)), `gap_pct` (Gap to Target), `shares_untracked`, earnings fields.
- `min_profit_captured_pct`: uses intrinsic value as the buy-back cost, so it is an **optimistic upper estimate**; labelled "(est.)".
- Recommended BTC ladder `_btc_targets`: 50 / 20 / 10% of the credit, rounded down to the dime.
- Roll fields: `_roll_target_date` (next real expiry for monthly-only tickers, else next week's Friday; `None` if expirations never fetched) and `_min_roll_premium` (credit clearing `MIN_ANNUALIZED_RETURN_PCT` on the strike).
- Table groups rows by symbol; sorting reorders within and across groups but never splits a symbol.

## Candidates

- **CC candidates**: positions with shares not covered by an open call. >= 100 uncovered shares lead (`meets_threshold`); `contracts_available` is negative (a short call). CC TO EXIT fields are copied from the wheel.
- **CSP candidates**: tickers wheeled at a net profit (bare option cycles included, so losses count). Eligibility `_csp_ticker_verdict` (security type, $10-$350, cap >= $1B for stocks, 10-day volume >= 1M); missing data keeps the row as `unverified`, never a pass. Sized at the CSP TO ENTER strike: `Qty = floor(free cash / collateral_per_contract)`. Free cash = Positions cash - open put collateral (frontend).
- **Stars** (`csp_star_score`, weights `CSP_STAR_WEIGHTS`): nine sub-scores + earnings and sector modifiers -> `raw_stars`; `stars = round(raw_stars)`, absolute, never re-graded across the list. Not a chance of profit, not a company verdict. Company quality is **not assessed**.

## Other cards

- **Open hedges**: open unpaired long legs; phase by DTE (`HEDGE_WIND_DOWN_DAYS` 60, `HEDGE_EXPIRING_DAYS` 7); message tone from the cycle's mark-to-market P&L.
- **Assignment risk**: a solvency test. Obligation = strike value of ITM puts; available = full cash (which already includes CSP collateral); shortfall = max(obligation - available, 0). Never compare against free-for-CSP cash (double count).
- **Workflow**: Attention / Take-Profit Candidate / Evaluate / Working, first rule wins, one-phrase `reason`. Flags for review, never advice. Take-Profit needs high capture **and** DTE <= 21.
- **Expiration calendar**: open legs bucketed by day/week/month with per-position capital, `at_a_loss`, `earnings_soon` (0-14 days); recent assignments/call-aways (~6 months) as faded realized bars.
- **Earnings**: amber + warning sign when 0-14 days out (`earningsCell`, `EARNINGS_WARN_DAYS`), days counted from today.

## Combined view

Each key has a `_combine_*` in `accounts.py` (concatenate and prefix ids; stars re-scored on the whole book's sector exposure). See [accounts.md](accounts.md).

## Tests

`tests/test_open_positions.py`, `test_cc_candidates.py`, `test_csp_candidates.py`, `test_open_hedges.py`, `test_assignment_risk.py`, `test_expiration_calendar.py`, `test_workflow.py`, `test_earnings_in_view.py`.
