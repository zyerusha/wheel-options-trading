# Net worth and benchmark

Whole-account figures from Positions snapshots, plus a money-weighted comparison against SPY and QQQ. Filter-independent (always the full account). Code: `Dashboard._build_net_worth`, `_build_benchmark`, `_build_wheel_return` in `wheel/api.py`; math in `wheel/benchmark.py`.

## Net worth

From the latest Positions snapshot: total value, cash, holdings including buy-and-hold positions the engine never sees. `untracked_equity_value` = shares the broker reports beyond what the engine's lots trace (bought before the export window).

## External cash-flow classification (`benchmark.py`)

Non-trade (`OTHER`) rows are classified by an ordered pattern list, most specific first: deposits/withdrawals count as external flows; dividends, fees, interest and corporate-action renames do not. `DISTRIBUTION NAME/SYMBOL CHANGE` must match before any generic "distribution" rule. Unmatched -> `UNCLASSIFIED`, excluded, one warning per distinct text.

## Benchmark replay

- `xirr`: Newton with bisection fallback, stdlib only.
- `simulate_benchmark_series`: replays the same external flows on the same dates into a synthetic index position (buy at that day's close, sell on withdrawal), marked at each date. Isolates strategy from timing of deposits.
- Opening balance = total value at the earliest snapshot, as a synthetic contribution; only later transfers are added. `accounts.json` `opening_balances` can supply an earlier start.
- Needs **two snapshots on different dates** (or an opening balance), otherwise unavailable with a plain reason; one date makes XIRR meaningless.
- `BENCHMARK_TICKERS = ("SPY", "QQQ")`; payload `benchmarks: [...]`, legacy `benchmark` = SPY.
- Combined: all accounts' flows pooled into one XIRR.

## Wheel return (`_build_wheel_return`)

Wheel-only money-weighted return vs the same dollars on the same dates in SPY (idle cash and buy-and-hold excluded both sides). This, not the whole-account XIRR, is what insights compare against SPY.

## Tests

`tests/test_benchmark.py`, `tests/test_cashflow.py`, `tests/test_positions.py`.
