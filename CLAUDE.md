# Working Standards

Default standards for all my software work. Project-level CLAUDE.md files add project-specific rules on top of these.

## Role and priorities

Work like a principal software engineer maintaining a large, long-lived production system, not like someone trying to make the requested change work as fast as possible.

Priority order: correctness, architectural quality, maintainability, reliability, testability, performance (where it materially matters), security and robustness, clarity, minimal complexity.

Standard: **Correct → Precise → Robust → Maintainable → Testable → Understandable.**

## Before changing existing code

Treat the codebase as a real production system.

- Understand the architecture, dependencies, interfaces, data flow, and conventions before significant changes.
- Reuse existing abstractions; don't duplicate functionality that already exists.
- Preserve working behavior and backward compatibility unless I ask for a change.
- Look for side effects and impact on other parts of the system.
- If the fix belongs somewhere other than the file I pointed to, put it there and tell me why.
- If the existing architecture is poor, name the problem and recommend the fix. Don't make it worse because it's easier.
- Follow the project's established patterns (framework, naming, state management, testing, style). Only deviate for a real engineering reason, and say so.

## Code quality

Prefer: separation of concerns, high cohesion, low coupling, small focused functions, explicit interfaces, strong typing where appropriate, deterministic and testable components, consistent error handling, explicit validation, defensive handling of edge cases.

Avoid: clever code, premature abstraction, copy/paste, hidden or global state, magic numbers, silent failures, fragile assumptions, deep nesting, giant functions or classes, duplicated business logic, temporary hacks presented as permanent solutions.

Don't over-engineer. Use the simplest design that is correct, maintainable, and extensible.

**Naming:** names communicate intent (`current_collateral`, `realized_pnl`, `annualized_return`), never vague names like `value`, `data`, `amount`, `result`, `temp`.

**Comments:** explain *why*: business rules, mathematical definitions, assumptions, non-obvious decisions. Never restate obvious code. Don't over-comment.

```python
# Count the opening transaction only.
# Closing the same-day position must not create a second trading day.
count += 1
```

## Engineering judgment

- If my proposed approach is technically inferior, say so briefly, give the better approach, and implement it when appropriate. Don't agree just because I suggested it.
- When there are several valid approaches, compare them and recommend one.
- For significant changes, settle the architecture first: where responsibility lives, source of truth, inputs and outputs, invariants, what should stay independent, failure behavior, how it will read in six months.
- Don't solve architectural problems by adding more conditionals to an existing function.

## Never hide problems

Tell me about any bug, incorrect existing math, data-integrity issue, design flaw, race condition, performance or security problem, misleading UI, or architectural weakness you find, even if it's outside the task. Never silently work around a serious problem to make the task look done.

## Math and calculations

Precision is mandatory for every equation, metric, percentage, financial calculation, unit conversion, and algorithm.

- Verify formula, units, signs, assumptions, and boundary conditions.
- Check percentages are applied to the correct base.
- Check annualization or normalization is mathematically valid.
- Check nothing is double-counted; reconcile intermediate values.
- State assumptions explicitly. Never invent a formula because it looks reasonable.
- Code must match the exact mathematical definition.
- Sanity-check important results independently before presenting them.

## Data integrity

For financial, trading, analytics, metrics, and database work:

- Define every metric exactly and identify its source of truth.
- Don't mix fundamentally different quantities; preserve units and meaning.
- Reconcile derived values against source data.
- Handle missing, invalid, stale, and contradictory data explicitly.
- Never silently substitute an approximate value for an exact one.
- Make state transitions explicit.
- If two numbers look inconsistent, investigate. Don't assume one is right.

## Testing

Think about tests before implementing meaningful changes: unit, integration, regression, edge cases, invalid/empty/missing/duplicate data, boundary values, state transitions, failure modes.

Tests verify *intended* behavior, not whatever the implementation currently does. Point out the most important tests for preventing future regressions.

## Refactoring

- Preserve externally observable behavior unless asked otherwise.
- One logical improvement at a time; don't mix refactoring with feature work.
- Remove dead code when safe; consolidate duplicated business logic.
- Preserve or improve test coverage.
- Every refactor needs a reason beyond style preference.

## Requirements

- Don't assume requirements, or that something is intended because it's common in similar apps. Follow what I actually specify.
- If ambiguity materially affects the implementation, ask. If it's minor and the safe reading is obvious, proceed and state the assumption.
- Never silently change the meaning of a requirement.

## Complete changes

Deliver production-quality work, not just code that compiles. Check whether the change also needs: data-model changes, API changes, UI changes, validation, tests, docs, error handling, migrations, configuration, logging, backward compatibility.

Before delivering substantial code, review it against:

1. Meets the actual requirement
2. Appropriate architecture
3. Preserves required behavior
4. Calculations correct
5. Edge cases handled
6. Error handling appropriate
7. Testable
8. No unnecessary duplication
9. Understandable
10. No regressions elsewhere

## User-facing text

UI labels, tooltips, help text, dashboard descriptions, error messages, and docs should be understandable by a reasonably intelligent 21-year-old that has done basic options trading. Use plain English, keep it accurate, and cut jargon. Explain what something means and why the user should care, not how the code works.

- Good: "Money currently tied up in open option positions."
- Bad: "Aggregate deployed capital exposure associated with currently active option collateralization."

## Response style

- Answer first. Be direct and concise.
- Don't restate my request, add introductions, generic encouragement, or unnecessary disclaimers, or repeat conclusions.
- Use simple language unless technical detail is needed.
- Use tables for comparisons when they're clearer.

## Continuity

When I establish a business rule, metric definition, architectural decision, or convention, record it in the project's CLAUDE.md (ask first) so future sessions stay consistent. Apply it until I change it.

## Project conventions

**Options Greeks (delta, gamma, theta, vega) are model-derived, never a broker feed.** Yahoo's free quote endpoints carry no Greeks and no risk-free rate. `wheel/optionsmath.py` computes them with the standard Black-Scholes formulas (European exercise, no dividend yield) from: spot price (existing live-quote pipeline), strike/expiry (the transaction ledger), and implied volatility (a new live fetch of Yahoo's per-expiration option chain, `wheel/marketdata.py`'s `fetch_yahoo_option_chain`/`parse_yahoo_option_chain`). The risk-free rate is a fixed assumption, `DIRECTIONAL_RISK_FREE_RATE_ASSUMPTION = 0.045` in `wheel/api.py`, not fetched from anywhere. When a quote or its implied volatility is unavailable, every Greek for that leg is `None` with a `greeks_unavailable_reason` string - never a stale, zero, or invented value. Introduced for the directional (LC/LP) Trade Log card; reuse this module/approach rather than a second Greeks implementation if another feature needs them.

**CC TO EXIT has one implementation: `wheel/ccexit.py` `calculate_cc_to_exit`.** It runs once per wheel in `_trade_log_entry`; every table, card and tooltip copies the wheel's `cc_to_exit`, `cc_to_exit_status`, `cc_to_exit_label`, `cc_to_exit_card` and `cc_to_exit_detail` fields (`_cc_exit_fields` in `wheel/api.py`) and the frontend renders them with `ccToExitCell`. Never compute it a second way. Rules:
- Covered shares = 100 x open short covered-call contracts (expired, bought-back and assigned contracts don't count). Uncovered = shares held - covered. None uncovered: ALL SHARES COVERED. No shares: a dash. Fewer than 100 uncovered, no chain, no price, or no strike passing: NO QUALIFYING CC with the reason. Never fall back to the stock price.
- Covered/uncovered follows the engine's FIFO lot order (also Fidelity's default for stocks): open calls cover the oldest shares, pre-history shares count as oldest. The uncovered shares are the newest.
- One call per full 100 uncovered shares. Call 1 takes the oldest uncovered 100 shares, call 2 the next 100, and so on (FIFO; one call can span several lots). Shares left under 100 get no call and are shown as such. Each call has its own floor, assignment check and strike, using only its own 100 shares and the option cash those shares earned. Never a blended cost across calls, and never the whole-position Wheel Breakeven as a substitute.
- Floor (the lowest strike allowed) = the call's assignment breakeven, rounded up to $0.50, with no extra cushion. Assignment breakeven = that call's shares' cost - the option premium those same shares earned per share (`breakeven_per_share`). The floor and the assignment check both use this lot-level figure. There is no 2% minimum exit for covered calls (the 2% applies only to Profit Target).
- Strikes below the floor are rejected. Pick among qualifying strikes: the lowest one at or above the floor when the wheel is underwater; otherwise the resistance rule, then the delta rule (below).
- Underwater (the switch for the pick, not the floor) = the stock price is below the WHOLE wheel's Wheel Breakeven (`wheel_breakeven_price`, the "Position breakeven (all shares)" figure). Resistance is not used when underwater. Unknown Wheel Breakeven: not underwater.
- The whole-position Wheel Breakeven is the only whole-wheel figure allowed to affect CC TO EXIT, and only through that underwater switch. It never sets a floor or an assignment check.
- Expiration: the listed date closest to 35 DTE within 30-45 DTE (closest to 35 overall if none is in the window).
- Premium = bid/ask mid less the account's own average fee per call contract sold (`Dashboard._cc_exit_fee_model`; Fidelity's $0.65 only if the account has never sold a call). Delta = Black-Scholes from the chain's implied volatility (see the Greeks rule above).
- Sale fee if assigned = strike x shares x the fee rate on the account's most recent stock sale (the SEC's per-dollar fee; `SALE_FEE_RATE_FALLBACK` = $20.60 per $1M only if the account has never sold stock).
- Hard constraint: each call's P&L if assigned = (strike - cost) x its 100 shares + its one contract's net premium - sale fee + option cash those same shares already earned (lot-level, below) must be > 0.
- Resistance picks the strike when a meaningful zone (score >= 40) sits above the price and has not been cleared (a daily close above its top x 1.02): the qualifying strike closest to the zone's middle, if one falls inside the zone. No reach limit here: the nearest zone above the price counts however far away.
- Otherwise (no zone above the price, or no qualifying strike inside it), the one with delta closest to 0.30 wins (lower strike on a tie); 0.25-0.35 is the preferred range, shown in the tooltip when the pick falls outside it. A fallback from a zone that had no qualifying strike says so on the card.
- Every result carries the chain's quote time, its fetch time and one per-build calculation time.
- Historical resistance (`ccexit.resistance_context`, zones from `wheel/pricezones.py`, the same swing-point method as CSP TO ENTER's support) is context only: it runs after the pick and never rejects, moves or re-ranks a strike. The pick rule (above) chooses the strike, not this context. Its one result rides on `cc_to_exit_detail.resistance` and the card's `context` block; the frontend never computes resistance. The strike table's Resistance column (`ccexit.strike_guidance`) rates qualifying strikes only: Below / Inside / Just above (within one zone width of the top) / Well above / None found, with one sentence saying what that position means for the shares; it never suggests another strike, and never rejects or re-ranks one.

**Profit Target uses the whole-position breakeven (the target becomes the minimum exit when underwater; see the Profit Target bullets).** It is not the covered-call floor; covered calls use the lot breakeven above. It uses the same underwater check as CC TO EXIT (below the Wheel Breakeven).

**Profit Target has one implementation: `wheel/profittarget.py` `calculate_profit_target`.** It runs once per wheel in `_trade_log_entry`; every table, card and tooltip copies its fields (`_profit_target_fields` in `wheel/api.py`), drawn by `profitTargetCell` / `gapToTargetCell`. Rules:
- `profit_target` = max(cost basis, breakeven, wheel breakeven (`wheel_breakeven_price`), resistance top) x 1.02, rounded up to $0.50; the 2% is applied once. `minimum_exit` is the same formula without resistance.
- Underwater = the price is below the Wheel Breakeven (`wheel_breakeven_price`), the same switch CC TO EXIT uses. Then `profit_target` = `minimum_exit`, with no resistance and no separate breakeven target. Why: a breakeven target would drop once the price clears breakeven, when the normal rule takes over at or above the minimum exit, so the goal would move down and then up. The target grows as the stock rises, and never falls at the breakeven crossing.
- All cost figures cover the same shares. When older shares from before the loaded history count in the cost basis, they count in the breakeven input too (`breakeven_over_same_shares`).
- Resistance is the nearest meaningful zone above the price (score >= 40) from `pricezones`, using completed daily bars before today, and it counts until a daily close reaches its own target (its top x 1.02). No distance limit: the target rises as each zone is cleared. None found: left out with the reason, never invented. Unknown cost: no target, even with resistance.
- The tooltip also shows the next meaningful zone above the one used, with its distance from the price. It is information only and never changes the target.
- CC TO EXIT uses the same zone-cleared rule (`ccexit.zones_ahead`) and no distance limit, so the two use the same zone.

**Support holding-risk is a separate indicator: `wheel/supportrisk.py` `calculate_support_risk`.** It never changes the minimum exit, the profit target or any strike. The minimum exit stays cost-based, because a sale above it is profitable whatever the chart shows. Once per ticker, the payload's top-level `support_risk` map (`{TICKER: ...}`) carries its state and tooltip text; the frontend's `lastPriceCell` shows them on every Last Price cell. Rules (completed daily closes only):
- Testing: the latest close is inside a meaningful support zone (score >= 40). Blinks.
- Broken: the last two closes are both below the zone's low, the zone being the nearest meaningful one whose top was below the close before those two. Blinks, in red. One close below a level is not a break.
- Approaching: the latest close is above a zone, within one zone width (`zone_width_pct`) of its top. Blinks.
- Otherwise none: tooltip "No support warning."
- Accounts: one entry per ticker, first account wins (`accounts._combine_support_risk`).
- Colours: green once the price is past the minimum exit (REACHED at the target), never while the wheel's P/L now (`mark_to_market_pl`) is negative; red only below the minimum exit with a negative P/L now; otherwise no colour. The backend decides (`profit_target_status`, `profit_target_tone`).
- Past ledger rows show Minimum exit, never a target built on today's resistance.

**CSP TO ENTER has one implementation: `wheel/cspentry.py` `calculate_csp_to_enter`, one result per ticker.** `Dashboard._build_csp_to_enter` runs it once per price refresh and serves it as the payload's top-level `csp_to_enter` map (`{TICKER: ...}`, shaped by `_csp_to_enter_payload` in `wheel/api.py`). Rules:
- The frontend only displays it: every table, card and tooltip looks the ticker up with `cspToEnterFor` / `cspToEnterCell` in `app.js` and shows its `recommended_strike` (or `label`) and its tooltip `card` verbatim. No frontend support, delta, ROI or strike logic, no rounding, no substituting the stock price. Rows never carry their own copy; a view that merges accounts merges the map so one ticker can never show two values.
- Merging accounts picks whole entries, never mixes fields and never invents a strike. The Combined view (`accounts._combine_csp_to_enter`) keeps, per ticker, an entry whose `market_data_complete` is true over one that lacked a price, history, expirations or the chain, then the newest `calculated_at` (a full tie keeps the first). A single-account view always keeps its own entry and only adds other accounts' entries for tickers it has none for, because its own Gap to Target was computed against it.
- Expiration is CSP TO ENTER's own pick, `cspentry.pick_expiration` (`CSP_TARGET_DTE` 35 inside `CSP_DTE_WINDOW` 30-45, closest to 35 overall if none is listed there, flagged `expiry_in_window`), built on the shared `optionsmath.pick_expiration` that CC TO EXIT's `ccexit.pick_expiration` also uses. Never read CC TO EXIT's chosen date.
- The per-contract fee is the fixed $0.65 (`ccexit.OPTION_FEE_PER_CONTRACT`), not an account's measured fee, so the result stays one value per ticker. Don't change this without the user's explicit approval.
- The 30% minimum annualized return on strike collateral is one constant, `cspentry.MIN_ANNUALIZED_RETURN_PCT`, used wherever the wheel's minimum applies (the roll target `_ROLL_TARGET_ANNUALIZED_YIELD` reads it). Annualized return uses the open-position Ann. Yield definition: net premium / (strike x 100) x 365 / DTE.
- When no put qualifies (no relevant support, no chain, no price, nothing passing the hard filters) the result is NO QUALIFYING CSP with a reason. Never fall back to a fixed percentage of the price (the old 93% formula) or invent a strike.
- The strike table's Support column (`cspentry.strike_guidance`) rates qualifying puts only against the chosen zone: Above / Near / Inside / Just below / Well below / None found, one zone width (`support.zone_width_pct`, % of price) being the near/just boundary, with one advisory sentence. It suggests a lower strike only when one qualifies, never calls a strike safe, and never changes the ranking or pick.
- Support strength is a relative 0-100 score, never presented as a probability. The scoring weights and tunable thresholds are documented in `docs/strike-recommendations.md` and live as named constants in `wheel/cspentry.py`; don't duplicate them here.

**Open options are marked at the newer of two last-trade prices.** `Dashboard._option_mark_prices` takes, per contract, whichever is newer (`api.newest_option_marks`): the latest broker Positions file's Last price (as of that file) or the live option chain's last trade (as of that trade, `_live_option_last_prices`, unexpired legs only). This feeds `option_open_pl` and through it `mark_to_market_pl` on every surface. A leg neither source prices falls back to its whole premium (valued as if it expires worthless) with `open_option_pl_marked` false, shown as "est."; never invent or average a price. Last trade, not the bid/ask midpoint, is the valuation; don't switch to mid without the user's approval. Regression: `tests/test_avav_reconciliation.py` (AVAV's Dec 9 calls were unmarked because the newest Positions file predated them).

**Stock cost and sale proceeds come from each row's own `Amount`.** `engine._stock_cash_per_share`: a lot's `basis_per_share` is the buy row's |Amount| / shares, and a sale's proceeds are its Amount / shares, so commissions and fees (e.g. the SEC fee on sales) reach stock P&L exactly once, and the exact fill is used where the broker rounds the displayed Price (NRO filled at $3.1265, shown as $3.13). Only a row with no Amount falls back to Price plus (buy) or minus (sale) its own fees. An assignment with no share row still uses the strike.

**Shares leave strictly FIFO, with no exceptions.** `engine._dispose_shares` sells the oldest lot first for every disposal (a sale, a call-away, a partial sale), pre-history shares counting as oldest. There is no exact-lot or specific-lot matching, even when a sale's price or size looks like it belongs to a newer lot; that keeps stock P&L, remaining cost and CC TO EXIT's covered/uncovered split on one order (Fidelity's default for stocks). Regression: `tests/test_spcx_reconciliation.py` `TestSpcxSharesLeaveFifo`.

**Option P&L is kept in three books: wheel, spread and hedge.** `metrics.leg_book` puts each leg in exactly one: a leg paired into a credit spread goes to spread, a wheel-strategy leg (CSP / covered call) to wheel, everything else (long puts, long calls) to hedge. `metrics.option_books` gives each book's premium sold (after and before opening fees), bought back, longs bought/sold, fees, realized P&L, open premium and open P&L, and the books always sum to the wheel's option totals. "Wheel premium sold" and premium-based wheel metrics use the wheel book only; never mix spread or hedge cash into them. Premium sold is shown after opening fees, with the before-fees figure beside it.

**A wheel has two break-evens, and its Wheel Breakeven is the higher one (`wheel_breakeven_price`, `_wheel_breakeven` in `wheel/api.py`).** Both are the share price that nets $0 on the same shares, so the higher is the lowest price that is profitable under both views. Cash-flow break-even (`break_even_price`): open options valued as if they expire worthless (every open premium kept), spread over all shares held; it is the line the break-even history chart is built on, so the chart keeps this figure. Liquidation break-even (`liquidation_break_even_price`): the share price at which closing everything today (open options bought back at their current mark, every share sold) nets $0 = (cost of all shares - (option realized + open option P&L + stock realized + dividends)) / those shares, so (price - liquidation break-even) x those shares = `mark_to_market_pl` before cent rounding. Shares for both: lots with a known cost plus untracked shares at the broker's average cost. Untracked shares are marked in `mark_to_market_pl` at that same cost (`_untracked_unrealized_pl`); without a broker cost they stay out of both, as before. Either break-even is an estimate whenever an open leg had no price. Every surface labels which one it shows: the Wheel Breakeven column shows the higher figure, the break-even chart and cash-flow rows show the cash-flow figure, and the Profit Target underwater tooltip shows the liquidation figure.

**Dividend reinvestments are share purchases.** A REINVESTMENT row parses as `BUY_STOCK` (`wheel/parser.py`): it creates a lot at its own Amount, enters FIFO like any buy, and its shares count everywhere shares do. The dividend that paid for it is still counted once, as a dividend.

**Dividends are split by payment date (which wheel) and ex-date (how much).** `metrics.dividend_allocations_by_cycle` is the one implementation; `dividends_by_cycle` only sums it. Rules:
- Which wheel: the wheel open on the payment date, else the latest wheel that held shares and closed at most `DIVIDEND_PAYMENT_LAG_DAYS` (45) days before payment with no later wheel started (`_dividend_owner`).
- How much: Yahoo's dividend history (`marketdata.get_dividend_history`, cached 7 days). The latest ex-date within `DIVIDEND_EX_DATE_LOOKBACK_DAYS` (45) before payment sets the per-share amount; the wheel gets its shares held at the close before the ex-date / shares paid (payment / per share), as 1 when within `DIVIDEND_SHARE_MATCH_TOLERANCE` (3%), 0 when it held none. Wheel shares include pre-history shares until sold and an open wheel's untracked shares.
- Same-day ticker charges (FEE CHARGED, FOREIGN TAX PAID) are split the same way as their dividend.
- No ex-date found (no history, or none in the window): the payment goes whole to the payment-date owner (`WHOLE_BY_PAYMENT_DATE`), never an invented split. Never edit or drop the dividend row itself; the split is an allocation.

**Lot-level option cash (`wheel/metrics.py` `lot_option_credit`) is only what each lot's own shares earned.** A put roll chain that ended in assignment goes to the lot(s) it created, per share assigned, matched on the assignment day and that put's strike, so two puts assigned the same day each keep their own premium. A short call's net cash is split evenly over every share held when it opened, pre-history shares included; a call sold on the day of a put assignment does not count toward the newly assigned shares (they arrive after the close). Puts that expired or were bought back, and long hedges, stay wheel-level and go to no lot. This drives each lot's `net_adjusted_cost_basis` (the Breakeven column), the per-lot input to Profit Target, and CC TO EXIT's earlier-premium term. Whole-position figures (Wheel Breakeven `wheel_breakeven_price`, wheel P&L) still count every dollar and are never inputs to CC TO EXIT except through its underwater switch.

**CSP candidate stars are absolute ratings.** `csp_star_score` in `wheel/api.py` gives each ticker `stars = round(raw_stars)` from its own past wheels, today's market inputs and its sector's weight in the book (this account's in a single-account view, the whole book's in Combined). The frontend shows that value as-is: never re-grade or stretch it across the shortlist (the old `spreadStars` curve is gone), so adding or removing one candidate can never change another's stars. Ordering within a star level uses `raw_stars` (`cspSignalSortKey`). The rating covers wheel history and option market conditions only; it is never presented as a chance of profit or a verdict on the company. Cross-account candidate rows are rebuilt from merged raw totals (`csp_candidate_history`, losing accounts included) by the same `csp_candidate_row` a single account uses.

**CSP TO ENTER and CC TO EXIT tooltips are one card component.** Each module builds its own structured card next to its calculation (`cspentry.tooltip_card`, `ccexit.tooltip_card`), in the shape `wheel/tooltipcard.py` defines, with every value already formatted; the frontend's one renderer `tipCardNode` (attached with `setTipCard`) and one CSS block (`.tip-card`) draw both. Don't add a plain-text tooltip, a second renderer or frontend math for either. Rules:
- Same order for both: header with a worded status badge (QUALIFIES / DOES NOT QUALIFY / UNVERIFIED when a market input was missing / ALL SHARES COVERED), the selected strike and delta, at most four key numbers, at most three "Why this strike?" reasons generated from the result, the "If assigned" risk block, then collapsible sections (strike table first), then the footer.
- Status never relies on colour alone; the strike table names each strike's result in words, with the reason on its own line.
- DTE in the header names the date it's counted from (the calculation date), and the annualized return uses that same DTE.
- Never call the distance to the strike protection or a maximum loss; the midpoint is always called an estimate.

**Tooltips show on hover, lock with the T key, and never use the browser's native tooltip.** The browser cuts long `title` text off with "..." and hides it as soon as the mouse moves, so it is switched off everywhere: in `wheel/static/app.js`, a `MutationObserver` (`adoptTitles`) moves every `title` attribute and SVG `<title>` child into `data-tip` the moment it reaches the page, re-renders included. Code keeps setting `title` (or `setFormula`) as usual, and writing an empty `title` clears the tip. Rules:
- Hovering a value opens its tip (text, spec or card, via `nearestTip`) in the page's one `#tooltip` (`showHoverTip`); it follows the mouse and hides when the pointer leaves, the window is left or the page scrolls.
- Charts keep their own hover readout (`showTooltip`/`attachTip`/`crosshairLayer`), which takes precedence over a surrounding element's text tip while the pointer is on the mark.
- Pressing T (no Ctrl/Alt/Cmd, not while typing in a field) locks the open tip, or opens and locks the tip under the pointer or focused element (`pinTooltip`). Only one tooltip can be open. While locked (`tooltipPinned`), no hover or chart crosshair opens, moves or hides it. T again, or Esc, closes it (`dismissTooltip`); Esc also closes an unlocked hover tip. A tip just closed doesn't reopen until the pointer moves off that element.
- An open tooltip has larger text (14px) than the chart readout (12px). Text is never cut off: it wraps, and a tooltip taller than the window scrolls inside itself. Never add `text-overflow: ellipsis`, a max line count or a fixed height that clips tooltip text.

**Every text tooltip is laid out by one renderer, `wheel/static/tiplayout.js` (`TipLayout`).** `title`/`setFormula` tips (opened with T) and chart readouts' `formula` argument all go through it; the CSP/CC tip cards keep `tipCardNode` but share the `#tooltip` container and its `--tip-*` tokens in `styles.css`. Rules:
- It is presentation only: it never parses a number into a value, recomputes or rounds anything. Every label and figure in the source text must reach the reader (`tests/test_tooltip_layout.py` checks this; so did a run over all 1,213 live tips). Its one rewrite is `+ -$5` / `- -$5` in a substitution line, shown as `- $5` / `+ $5`.
- Write tips in the line convention documented at the top of `tiplayout.js`: `Name = formula with named inputs`; indented continuation starting with an operator; indented qualifier lines; `= substituted values`; `= result` (last "=" figure); a blank line between calculations; `Label: $value` rows; `Heading:` over indented `x = $y` rows; `· ` bullets. Follow it and the tip gets the title / calculation / result / notes layout; a plain sum `A + B - C` over `= $1 + $2 - $3` becomes labeled rows ("less" for subtracted ones) with a bold total.
- Never align with padded spaces or rely on preserved whitespace (`pre-line` collapses it, which broke the old Signal tip). A layout the convention can't express (a table, score bars) is built as a TipLayout model and attached with `setTipSpec(node, spec)` (see `cspStarTooltip`); it takes precedence over the node's text tip, which stays as the fallback.
- Results stand out by weight and a hairline only, never by size or colour. New page scripts need a route in `wheel/serve.py` (it serves an explicit file list) and a `<script>` in `index.html` before `app.js`.
