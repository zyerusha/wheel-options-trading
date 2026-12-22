# Financial calculation audit: report

Audit date: December 20, 2026. Branch: `zy-credit-spreads` (all changes uncommitted at the time of writing).

## Status

**The checking is complete: every figure below is verified, shown to be wrong, or listed as unresolved with the reason. The fixes are not complete.** The profit, cost, fee, dividend, cash flow and break-even figures reconcile. **joint's and Combined's whole-account returns are still wrong**, because of a starting balance in the settings; see [Open defects](#open-defects-not-fixed). No historical transaction was edited, no ticker has its own exception, and no figure was rounded to make a gap disappear.

| | Count |
|---|---|
| Defects found and fixed | 34 |
| Defects found, not fixed | 2 |
| Metric groups not independently verified | 4 |
| Unresolved items (data gaps or known limits) | 6 |
| Decisions that need your approval | 1 |

## How it was checked

- **Independent recomputation.** A separate script rebuilds every ticker's option P/L, stock P/L, fees, dividends, open contracts and shares straight from the raw Fidelity CSVs, without using any of the app's code, and compares the results with the app's payload for every account.
- **Hand-worked regression cases.** AVAV (zafrir-ira, wheel AVAV-2026-1) and SPCX are frozen row by row in tests. Every expected figure is worked out with plain arithmetic in the test itself, never by calling the code under test a second way.
- **Dashboard reconciliation.** Each account's headline totals are checked against the sum of its wheels, and the Combined view against the sum of the accounts.
- **Visual check.** The rebuilt charts were inspected in a headless browser with real data, including hover readouts.

## Definitions (source of truth)

These rules are recorded in `CLAUDE.md` and the docs, so later work keeps them.

| Rule | Definition |
|---|---|
| Lot order | Shares always leave first in, first out (FIFO). No exact-lot matching. Shares held before the oldest export count as oldest. |
| Stock cost and proceeds | Each buy or sell row's own Amount, so commissions and SEC fees count once, at the exact fill price. |
| Option books | Every option leg is in exactly one book: **wheel** (cash-secured puts, covered calls), **spread** (credit spread legs) or **hedge** (long puts and calls, LEAPS included). The books add up to the wheel's option totals. |
| Premium sold | Shown after opening fees, with the before-fees figure beside it. Wheel premium uses the wheel book only. |
| Open option value | The newer of two last-trade prices: the latest broker Positions file, or the live option chain. An option neither prices is counted at its whole premium and labelled "est.". Last trade, not the bid/ask midpoint. |
| Two break-evens | **Cash-flow**: open options assumed to expire worthless. **Liquidation**: the share price at which closing everything today nets $0; it ties exactly to mark-to-market P/L. |
| Mark-to-market P/L | Option P/L realized + stock P/L realized + dividends + stock P/L unrealized + open option P/L. Portfolio total = sum of each wheel's cent-rounded figure. |
| Dividend reinvestments | Share purchases: they create a lot at their own Amount and join FIFO. |
| Dividends | **Which wheel**: the one open on the payment date, else one that closed within 45 days before it. **How much**: the wheel's shares at the ex-date (from Yahoo's dividend history) divided by the shares paid on. Same-day fees and foreign tax are split the same way. With no ex-date on record, the payment goes whole to the payment-date wheel. |
| Market clock | "Has the session closed?" is decided on New York time, never the computer's own clock. |

## Defects found and fixed

| # | Defect | Effect before the fix | Fix | Regression test |
|---|---|---|---|---|
| 1 | Stock cost and sale proceeds used the displayed Price | Stock fees left out of stock P/L; rounded fills used (NRO $3.1265 shown as $3.13) | Each row's own Amount | `test_avav_reconciliation` (stock fees) |
| 2 | Open options priced only from the newest Positions file | AVAV's Dec 9 calls had no price (the file predated them) | Newer of the Positions file or live last trade | `test_avav_reconciliation` |
| 3 | A sale could match a specific lot instead of the oldest | SPCX call-away booked the wrong cost | Strict FIFO everywhere | `test_spcx_reconciliation` (realized −$575.32) |
| 4 | Wheel premium mixed with spread and hedge cash | Premium and premium-based metrics overstated or understated | Three option books | `test_ledger_accounting` |
| 5 | Total fees re-added from rounded split rows | Off by cents | Exact engine total | `test_ledger_accounting` |
| 6 | Dividend reinvestments booked as negative dividends | They cancelled the dividend's income and left the bought shares untracked | Reinvestment = buy | `test_ledger_accounting` |
| 7 | Dividend fees and foreign tax had no label of their own | Hard to tell a charge from a dividend in the ledger | "Dividend tax/fee" type, split with its dividend | `test_ledger_accounting` |
| 8 | Dividends paid after a wheel closed were lost | Wheel P/L too low | 45-day payment window | `test_ledger_accounting` |
| 9 | Whole dividend credited to the wheel even when the account held other shares of the ticker | Wheel P/L too high (this dividend rework, items 8 and 9 together, moved Combined by −$103.04) | Split by ex-date shares | `test_ledger_accounting` |
| 10 | Only one break-even was shown, without saying it assumes open options expire worthless | It did not match mark-to-market P/L | Cash-flow and liquidation break-evens shown separately | `test_avav_reconciliation` (139.59 and 141.13) |
| 11 | Weekly PPD series stopped at the last week with realized P/L | Chart ended early | Runs through the view's end | `test_avav_audit` |
| 12 | A closed wheel's PPD chart divided by the account's days, not the wheel's | $4.07/day beside a $189.18/day headline | Uses the wheel's own end date | `test_avav_audit` |
| 13 | A ledger row's lot break-even counted calls sold later the same day | AVAV Dec 9 $145 row showed 139.59 instead of 140.64 | Each row stops at its own fill | `test_avav_audit` |
| 14 | P/L waterfall gridlines padded to odd values | MU showed a "$53k" line that wasn't a value | Round gridlines | (visual) |
| 15 | Break-even chart shading was a flat rectangle | Shaded areas where price was above break-even | Shading follows both lines | `test_breakeven_chart` |
| 16 | Prices fetched during market hours saved as the day's close (the clock assumed Eastern time; the machine is on Pacific) | 108 price files ended on an intraday price that was never refetched (AVAV Dec 18: $136.695 vs $137.33) | New York clock; refetch a bar written before its close | `test_marketdata` |
| 17 | A day's close was fetched only after the next session also closed | Chart rows briefly used the previous close without saying so | Fetch each close once it posts | `test_marketdata` |
| 18 | Cumulative Wheel P/L chart had no market values for past dates | Unrealized stock P/L appeared only on the last point | One line per part (options, stock sold, stock held, dividends), Total = their sum, option book split in the tooltip | `test_pnl_history`, `test_cumulative_pl_chart` |
| 19 | Money-market funds SPAXX and FDRXX had no price on older dates, because Yahoo keeps only about a month | Left out of unrealized P/L with a warning; dollar effect $0, since they cost $1.00 and are worth $1.00 | Fixed $1.00 share price, used only when no close exists and switched off if any fetched close differs. Every trade in the exports was at $1.00 | `test_pnl_history`, `test_marketdata` |
| 20 | zafrir-ira's $554,000 opening balance was ignored: saved as "IRA", but the folder is "zafrir-ira" | Return showed -29.5% (from Aug 8, 2026, annualized) | Renamed in `data/accounts.json`: +18.07% a year from Jan 1, 2025 (only as good as the $554,000) | (setting) |
| 21 | Total Position ROI counted open gains and losses on shares but not on options | zafrir-ira 12.94%; now 11.38% | Uses the same money as mark-to-market P/L, at every level | `test_metrics` |
| 22 | In a date-filtered view, wheel rows used the full-history wheel of the same id, and open options without their price | zafrir-ira 2026: rows summed to $93,101.13 option P/L against the account's $93,735.33, and -$71,797.29 open options against -$18,175.97 | Each row is measured from its own trades and prices | `test_api` |
| 23 | Wheel comparison priced shares today but the index at the last trade's date | zafrir-ira lead over SPY $155,351, now $122,443 (items 23 to 26 together); over QQQ $156,609, now $113,138 | One valuation moment for shares, options and index | `test_return_audit` |
| 24 | Credit spreads counted as money in at the full strike | wheel-trading $27,934 "ahead" of SPY | Width while both legs are open; no comparison when the index replay goes negative | `test_return_audit` |
| 25 | Shares bought on an assignment day taken for the assigned shares | WFC $4,350 never counted as money in | Each lot records whether it came from an assignment | `test_return_audit` |
| 26 | Open options missing from the wheel's ending value | $2,550.65 left out in zafrir-ira | Included at the usual marks | `test_metrics` |
| 27 | "Electronic Funds Transfer Paid" and "Transferred from/to" rows not counted as money in or out | wheel-trading +31.55%, now -12.02% for the period (-37.94% a year) | Classified as flows | `test_return_audit` |
| 28 | Combined counted moves between your own accounts as new money | Combined return wrong | Dropped by the account the row names | `test_return_audit` |
| 29 | Periods under a year shown as yearly rates, with no dates | zafrir-roth showed -29.19%; its actual loss was 10.22% | Plain return under a year; every tile shows its period | `test_return_audit` |
| 30 | A deposit after the last snapshot counted as money in | No real case | Ignored | `test_return_audit` |
| 31 | Combined capital dropped an account to $0 after its export ended | $806,717.14, now $1,041,043.48; Combined average capital $539,420, now $544,649 | Last known capital carries forward | `test_return_audit` |
| 32 | Days to expiration and days to earnings counted from the last trade | AVAV 15 days, now 11 | Counted from today; a passed expiration says "expired" | `test_return_audit` |
| 33 | Missing prices, settings problems and unusual trades never shown | Nothing on screen | Listed in the notices | (visual) |
| 34 | shira-ira's opening balance ignored because of its date format | Started Aug 8, 2026 | Date corrected; an opening balance for an unknown folder now warns | (setting) |

## Verified metrics

"Independent" means recomputed from the raw CSVs or by hand, not by the app.

| Metric | Verified by | Result |
|---|---|---|
| Option P/L realized, per ticker | Independent script, all accounts | Matches (exceptions under Unresolved) |
| Premium sold, before and after fees | Script; AVAV by hand | Matches. AVAV $13,554.00 before fees, $13,533.86 after |
| Bought back | AVAV by hand | $5,038.03 ($5,030.00 + $8.03 fees) |
| Open premium | AVAV by hand | $1,825.99 |
| Fees and commissions | Script; AVAV by hand | Matches. AVAV $28.17 |
| Stock P/L realized (FIFO) | Script; AVAV and SPCX by hand | Matches (MU and QQQ explained below) |
| Stock P/L unrealized | Script, at the same prices | Matches. VEON 50 cents and SNEX 7 cents differ only because the payload shows the price rounded to the cent |
| Open option P/L (marked) | AVAV by hand; mark source rule tests | Matches. AVAV $904.99 |
| Mark-to-market P/L, per wheel | AVAV by hand | −$2,277.17 |
| Mark-to-market P/L, portfolio | Sum of wheels, every account | Exact to the cent |
| Combined view | Sum of accounts | $150,614.80 = sum of the accounts |
| Shares held and open contracts | Script, all accounts | Match, apart from RIVN and HPQ below (MU 100 shares confirmed) |
| Cash-flow break-even | AVAV by hand | $139.59 |
| Liquidation break-even | AVAV by hand; reconciles to MTM | $141.13 |
| Per-lot break-even | AVAV by hand | $142.18 and $137.00 |
| Running break-even per ledger row | AVAV by hand | $140.64 after the $145 calls, $139.59 after the $160 calls |
| Profit target | AVAV by hand | $157.00 |
| Days active / days held | AVAV by hand | 93 / 90 leg-days |
| Profit per day | AVAV by hand | $71.72 per day active, $74.11 per day held |
| Average capital | AVAV by hand | $85,570.74 over 94 days |
| Return on average capital (annualized) | AVAV by hand | 30.59% |
| Win rate | AVAV by hand | Matches |
| Roll rate | AVAV by hand | Matches |
| Average days in trade | AVAV by hand | Matches |
| Capital committed now | AVAV by hand | $92,250.00 |
| Lot-level option credit | AVAV by hand | $2,130.02 and $2,483.91 to the two lots |
| Dividend attribution and split | Hand-worked cases (IVV, NRO, PBR) | Matches the rule |
| Option books add up | Every account and Combined, every date | Exact (each book rounded on its own can miss by a cent; shown as "Rounding") |
| Cumulative P/L history, today's point | Every account and Combined | Equals mark-to-market P/L exactly |
| Cumulative P/L history, past dates | Close-based value vs live value on a non-trading day | Match after the price fixes (51-cent difference: VEON's live quote $76.365 vs chart close $76.37) |

### Account-level checks

Recomputed from the raw exports and Positions files with code that uses nothing from the app.

| Metric | Scope | Result |
|---|---|---|
| Monthly cash flow (options, dividends, charges, net) | Every month of zafrir-ira, joint, wheel-trading, shira-ira, oshaughnessy | Exact. Weekly totals equal monthly totals, and Combined equals the sum of accounts |
| Realized P/L by month | Same five accounts | Exact, except MU (19 cents) and QQQ ($57.40), explained below |
| Net worth, cash, option value | All seven accounts, Nov 30 Positions file | Exact |
| Daily capital: stock cost, put collateral, long options | joint, wheel-trading, shira-ira, oshaughnessy | Exact on every day |
| Daily capital, same parts | zafrir-ira, 717 days | Largest sampled gap $200 of $468,445; QQQ explains $57 |
| Average and peak capital, average monthly income, cash-on-cash, profit per day, Wheel ROC, Net Option Yield | Same five accounts | The arithmetic is right for the stated formulas |
| Open-position Ann. Yield | All 5 open covered calls | Exact |
| CC TO EXIT and CSP TO ENTER | 22 call picks, 17 put picks | Money arithmetic and the hard limits hold. The delta itself was not recomputed |
| Whole-account return (XIRR) | zafrir-ira, portfolio-positions, oshaughnessy, shira-ira | Right; periods under a year show the plain return, and a selected date range shows its own return (or says which account value is missing) |

## Open defects (not fixed)

| # | Defect | App shows | Should be | Where |
|---|---|---|---|---|
| D | joint's opening balance in `data/accounts.json` is $94,000; working back from the Aug 8 snapshot gives about $245,900 | joint +165.1% since Jan 1, 2026; Combined +28.1% a year | about +2.8% and +15.5% a year if $245,900 is right | your settings |
| O | An expired call that has no closing trade on file still counts as covering shares | RIVN (joint) says ALL SHARES COVERED; its call expired Nov 6 | Expired calls should not cover shares | CC TO EXIT's inputs |

**Why the zafrir-ira wheel (+28%) and account (+18%) differ:** the periods are now close (from Feb 2025 and Jan 2025), but the account return also covers cash, hedges and shares outside the wheel.

## Not independently verified

| Metric group | Why |
|---|---|
| Projections | They depend on assumptions you type in, not on your records |
| Candidate stars and the spread scanner | Ratings and screening, not accounting |
| Option delta and support/resistance scores | Model estimates; only the money arithmetic was checked |
| fidelity-go-account and portfolio-positions beyond net worth, account return, mark-to-market and the P/L chart | fidelity-go-account has no transaction file; portfolio-positions was left out of the recompute |

### Dashboard totals at the time of the audit

All-time view, live prices on Dec 20, 2026 (a Sunday, so the prices are Friday's closes).

| Account | Option realized | Stock realized | Dividends | Stock unrealized | Open options | Mark-to-market |
|---|---|---|---|---|---|---|
| zafrir-ira | $125,691.90 | $69,848.85 | $19,822.31 | −$64,409.77 | −$18,175.97 | $132,777.33 |
| joint | $4,291.01 | $18,691.45 | $12,381.26 | −$16,392.37 | $50.34 | $19,021.70 |
| wheel-trading | $10,553.35 | −$10,826.92 | $40.65 | −$1,100.03 | $103.01 | −$1,229.94 |
| portfolio-positions | $0.00 | $16.29 | $53.98 | $1,695.65 | $0.00 | $1,765.92 |
| oshaughnessy | $0.00 | $0.00 | $18.66 | −$1,351.35 | $0.00 | −$1,332.70 |
| shira-ira | $0.00 | $0.00 | $0.00 | −$387.51 | $0.00 | −$387.51 |
| **Combined** | | | | | | **$150,614.80** |

Within the 2026 view of zafrir-ira, the open options of −$18,175.97 are mostly hedges and long options (LEAPS): −$19,687.28 open, against $1,511.31 for open wheel options.

## Unresolved

| # | Item | Size | Why it can't be closed in code | What would close it |
|---|---|---|---|---|
| 1 | TGT (wheel-trading): a long call sold on Feb 2, 2026 for $1,599.33 has no opening trade in any export | $1,599.33 cash, true profit unknown | The cost isn't in the data. The app counts $0 and warns "closing rows had no matching open lot" | An export covering the purchase, or its cost |
| 2 | RIVN Nov 6 call (joint) and HPQ Nov 27 call (wheel-trading) still show as open | $50.34 and $103.01 counted in full | The Positions files show both are gone and the shares still held. RIVN was closed before Nov 2 at an unknown price. HPQ was gone by Nov 30 with the stock below the strike, but whether it expired or was bought back is not recorded. New HPQ Dec 4 $34.50 calls appear in no export | Accepted as a limit of the data |
| 3 | zafrir-ira history after Oct 21 has no dividend rows | About $11 for MU; other tickers unknown | Missing from the export | A newer export |
| 4 | QQQ (zafrir-ira): 0.194 shares held before the oldest export | $57.39 shifted between realized and unrealized stock P/L; total unchanged | Their purchase cost isn't in the data | An older export |
| 5 | Open options are valued only on today's chart point | Today's Total drops by the open options (−$18,175.97 in zafrir-ira 2026) | No past option prices exist | Not fixable; stated on the chart |
| 6 | Shares bought before the oldest export have no known cost | Left out of unrealized P/L and the liquidation break-even | Cost isn't in the data | Older exports |

Not defects, for the record:
- **MU, 19 cents:** the app is right. The broker's running cash balance shows the 100-share sale came first on Sep 11, 2025, as the app has it. The checking script had that day's sales in the wrong order.
- **AXL / DCH:** AXL puts that later appear as DCH after a symbol change are matched by the app. The script, which has no rename handling, sees them as two tickers; the amounts are equal ($537.27 and $296.63).
- **Dividends on shares outside a wheel** are left out of wheel P/L by rule. In the 18 ticker/account pairs where this applies, the wheels get $4,449.75 of $10,279.01 paid. The rest was paid on shares no wheel held at the ex-date (for example all of ABR, KSPI and KEY in zafrir-ira).

## Needs your approval

| Decision | Impact | Current behaviour |
|---|---|---|
| Value open options at the bid/ask midpoint instead of the last trade | +$836, all in zafrir-ira | Last trade (unchanged; changing it needs your approval) |

## Tests

- Full suite: 1,579 tests; the same 42 failures as before the audit.
- The only failures are the 42 that existed before the audit (8 failures and 34 errors in test_open_positions, test_accounts, test_open_hedges, test_cspentry, test_spreadscanner, test_merge, test_expiration_calendar, test_engine and test_serve). None are new.

Added or extended by the audit:

| Test file | Tests | Covers |
|---|---|---|
| `test_avav_reconciliation.py` | 38 | The 26 AVAV rows, both break-evens, open option marks, performance metrics, stock fees |
| `test_avav_audit.py` | 24 | Raw broker rows, days, capital, ROC, PPD charts, per-row break-evens |
| `test_ledger_accounting.py` | 31 | Reinvestments, ticker charges, option books, dividend attribution and split, Yahoo dividend history |
| `test_spcx_reconciliation.py` | 16 | FIFO on call-away |
| `test_pnl_history.py` | 17 | Cumulative P/L history, by hand |
| `test_cumulative_pl_chart.py` | 10 | The chart shows backend figures unchanged |
| `test_breakeven_chart.py` | 14 | Break-even chart shading |
| `test_marketdata.py` (new cases) | 13 | New York clock, intraday cache bars, refresh timing |

The ones that matter most for preventing regressions:
- AVAV liquidation break-even equals mark-to-market P/L.
- The portfolio's mark-to-market is the sum of its wheels.
- The option books add up to the option total.
- A cached bar written before its close gets refetched.
