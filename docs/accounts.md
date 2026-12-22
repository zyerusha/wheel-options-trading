# Accounts and the Combined view

`wheel/accounts.py`. Transaction exports carry no account column, so **the folder is the account boundary**.

## Discovery (`AccountRegistry.refresh`)

- Each subfolder of `data/` = one account; loose files in `data/` = the implicit `default` account.
- One `Dashboard` per account (the unmodified single-account pipeline).
- Account numbers found in any Positions file but claimed by no folder get their own **positions-only** Dashboard (Net Worth and holdings only).
- A folder's account number comes from `accounts.json` `folders`, else the most recently seen snapshot (heuristic).
- Rebuilds are triggered by a fingerprint of the files on disk (`_subfolder_fingerprint`).
- `_prefetch_market_data` fetches quotes once for all accounts (`LiveQuoteBatch`).

## `data/accounts.json` (`load_account_config` -> `AccountConfig`)

| Key | Effect |
|---|---|
| `folders` | `{folder: account number}`; filters that folder to that account's Positions rows from any file, others dropped with a warning |
| `ignore` | hide accounts by number or exact `Account name` (case-insensitive) |
| `opening_balances` | `{folder: {date, balance}}` or a list of them; the earliest is an extra early flow for the benchmark comparison, and any of them can be the starting or ending value of the whole-account return for a selected date range |

UI state (selected account, range, filters, theme, settings) lives in `data/config.json` via `wheel/ui_config.py`, not here.

## Combined view (`AccountRegistry._build_combined`)

Aggregates **already-built per-account payloads**; never pools transactions (that would merge two accounts' same-ticker wheels).

- Cycles, tickers, Trade Log, open positions, hedges, CC candidates: concatenated, tagged by account, `cycle_id` prefixed with the account id.
- Capital and P/L series: summed day by day. Period P/L: summed by period key.
- Portfolio ratios: recomputed from combined absolutes (`_combine_portfolio`), never averaged.
- Benchmark/XIRR: one pooled cash-flow stream (`_combine_benchmark`, `_combine_wheel_return`).
- `csp_to_enter`: `_combine_csp_to_enter` picks whole entries per ticker (complete market data first, then newest `calculated_at`). A single-account view keeps its own entries and only adds other accounts' for missing tickers.
- CSP candidates: built from merged raw totals (`csp_candidate_history` -> `merge_csp_history` -> `csp_candidate_row`). Even a single-account view uses every account's history, re-scored against that account's sector exposure.

Each `_combine_*` function matches one payload key. **Adding a payload key means adding its combine rule** (or deciding it is account-only) and a test in `tests/test_accounts.py`.

## API

- `GET /api/accounts`: every account plus `default_account_id`.
- `GET /api/dashboard?account=<id>|combined`.
- Upload/select routes target the default account; per-account uploads go through `_accept_account_upload` in `serve.py`.
