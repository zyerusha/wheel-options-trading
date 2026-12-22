# Net worth and benchmark

Whole-account figures from Positions snapshots, plus a money-weighted comparison against SPY and QQQ. Filter-independent (always the full account). Code: `Dashboard._build_net_worth`, `_build_benchmark`, `_build_wheel_return` in `wheel/api.py`; math in `wheel/benchmark.py`.

## Net worth

From the latest Positions snapshot: total value, cash, holdings including buy-and-hold positions the engine never sees. `untracked_equity_value` = shares the broker reports beyond what the engine's lots trace (bought before the export window).

## External cash-flow classification (`benchmark.py`)

Non-trade (`OTHER`) rows are classified by an ordered pattern list, most specific first: deposits/withdrawals count as external flows; dividends, fees, interest and corporate-action renames do not. `DISTRIBUTION NAME/SYMBOL CHANGE` must match before any generic "distribution" rule. `TRANSFERRED FROM/TO` (cash or shares) and `Electronic Funds Transfer Paid` are flows for the account they appear in; share lending and cash/margin journals are not. Unmatched -> `UNCLASSIFIED`, excluded, one warning per distinct text.

## Benchmark replay

- `xirr`: Newton with bisection fallback, stdlib only.
- `simulate_benchmark_series`: replays the same external flows on the same dates into a synthetic index position (buy at that day's close, sell on withdrawal), marked at each date. Isolates strategy from timing of deposits.
- Opening balance = total value at the earliest snapshot, as a synthetic contribution; only later transfers up to the ending snapshot are added. `accounts.json` `opening_balances` can supply an earlier start.
- Needs **two snapshots on different dates** (or an opening balance), otherwise unavailable with a plain reason; one date makes XIRR meaningless.
- `BENCHMARK_TICKERS = ("SPY", "QQQ")`; payload `benchmarks: [...]`, legacy `benchmark` = SPY.
- Combined: all accounts' flows pooled into one XIRR. A transfer naming another included account (`counterparty_account`) is dropped once that account is in the total, even when only one side is on file.
- `headline_return`: periods under 365 days show the plain return, never a yearly rate (`return_pct`, `return_annualized`); `xirr_pct` stays the yearly rate. Every tile shows its period.

## Whole-account return tile (`account_return`)

`Dashboard._build_account_return(start, end)`; Combined: `accounts._combine_account_return`. The one figure here that follows the page's date range (tickers and status don't apply).

- Range selected: money-weighted return for that range, never yearly. No range: per full year over everything on file, or the plain return under 365 days.
- `benchmark.return_window` picks the two account values. Each edge needs one (Positions file or `accounts.json`) within `RANGE_VALUE_TOLERANCE_DAYS` (7). A range past the last value ends there; one starting before the account had any activity starts at its first value.
- No value on file: unavailable, with `missing_value_on` (and `missing_accounts` in Combined). Never estimated, never another period shown as the selected one; `since_first_value` carries the longest measurable period under its own dates.
- Gain = ending value - starting value - net money added.

## Wheel return (`_build_wheel_return`)

Wheel-only money-weighted return vs the same dollars on the same dates in SPY (idle cash and buy-and-hold excluded both sides). This, not the whole-account XIRR, is what insights compare against SPY.

- One valuation moment: shares, open options and the index are all at their latest price (`_wheel_valuation`); `as_of` is that session.
- Capital per option is `capital_timeline`'s: a credit spread counts its width while both legs are open. Shares bought on an assignment day are money in; only `ShareLot.from_put_assignment` lots reuse the put's cash.
- Ending value includes open option P/L at the same marks as `option_open_pl`. Ending value - net money in + dividends = mark-to-market P/L of the wheels covered. Shares bought outright in a wheel that never sold a call are left out of both sides.
- No index comparison when the replay would go negative (`replay_goes_negative`); the entry carries `unavailable_reason`.

## Tests

`tests/test_benchmark.py`, `tests/test_cashflow.py`, `tests/test_positions.py`.
