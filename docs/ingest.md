# Ingest: broker files to transactions

How raw Fidelity CSVs become the immutable inputs everything else reads. Nothing is switched on filename or file shape; every variation is detected from the data.

## File kinds and modules

| File | Detected by | Module | Output |
|---|---|---|---|
| Transaction history (`History_for_Account_*.csv`) | header starts `Run Date` (`api.looks_like_export`) | `wheel/parser.py` | `Transaction` list + `ParseReport` + `MergeReport` |
| Portfolio Positions (`Portfolio_Positions_*.csv`) | header starts `Account number` | `wheel/positions.py` | `AccountSnapshot` list (each with frozen `PositionRow`s) |
| Closed lots (`Portfolio_Closed_Lots_*.csv`) | own parser | `wheel/closed_lots.py` | per-lot realized gains (Realized Gains tab) |
| Overrides | fixed names in `data/` | `wheel/reference.py` | `earnings.json`, `fundamentals.json` (per-field overrides over Yahoo data) |
| Account config | `data/accounts.json` | `wheel/accounts.py` | see [accounts.md](accounts.md) |

Discovery: `api.discover_exports` and `positions.discover_position_snapshots` scan `paths.DISCOVERY_DIRS` (project root and `data/`); account subfolders are handled by `accounts.discover_account_dirs`. Data dir comes from `wheel/paths.py` (`WHEEL_DATA_DIR`).

Not supported: Fidelity's multi-account transaction-history download (`Account` columns, different headers). It is detected (`looks_like_multi_account_export`) and refused rather than imported with zeroed amounts; see `tests/test_multi_account_export.py`.

Pipeline entry: `parse_exports(paths) -> (transactions, reports, merge_report)` = `parse_fidelity_csv` per file, then `merge_transactions`. Actions are string constants (`STO, BTC, BTO, STC, ASSIGNED, EXPIRED, BUY_STOCK, SELL_STOCK, OTHER`), not an enum.

`Transaction` (frozen) key fields: `row_id`, `run_date`, `action`, `underlying`, `occ_symbol` / `right` / `strike` / `expiry`, `contracts` (signed, negative = sold), `amount` (fee-net cash), `as_of_date`, `source`. `event_date` = as-of date or run date.

## Transaction parsing (`parser.py`)

- **Transposed columns.** Some exports swap `Quantity` and `Price ($)`. `_detect_swapped_columns` scores both readings (whole contract counts, positive prices, sale sign vs cash sign) and picks the winner. The `Amount` check cannot detect orientation (it is symmetric).
- **Row order.** Descending files are reversed at parse time; `row_id` breaks same-day ties, so order matters.
- **As-of dates.** Assignments/expirations post a day late with `as of <date>` inline. `Transaction.event_date` prefers the as-of date. Three formats are parsed: `Sep-17-2025`, `02-20-26`, `2025-09-17`.
- **Action classification** (`_ACTION_PATTERNS`, ordered most specific first). `YOU BOUGHT ASSIGNED PUTS ...` must match before the bare `ASSIGNED` rule, or the share row is dropped with its cash.
- **Pending reposts.** A `"Processing"` row later re-posted byte-for-byte is dropped (`_drop_pending_reposts`) only when an identical settled twin exists in the same file.
- **Non-trade rows** (dividends, collateral marks, transfers) become action `OTHER`; they are excluded from trade reconciliation and classified later by `benchmark.py` / `cashflow.py`.
- **Cash is the broker's `Amount ($)`**, fee-net. The engine never recomputes cash from price x quantity.

## Merging overlapping exports (`merge_transactions`)

- Identity key: date, symbol, action, direction, size, quoted price, with all whitespace stripped and the as-of phrase normalized. Commission, fees and amount are **not** in the key (Fidelity re-rounds them between downloads).
- Kept count = **max count seen in any one file**, never the sum. Overlapping files dedupe; genuine repeated fills inside one file survive; loading a file twice is a no-op.
- All copies of a trade come from one chosen file to preserve intra-day order; merged rows are renumbered chronologically.
- Limitation: no account column, so two accounts' identical trades would merge. That is why accounts are separated by folder.

## Positions snapshots (`positions.py`)

- One row per holding at one moment. As-of instant = the footer `Date downloaded ...`; filename date is only a fallback.
- Short option symbols carry a leading space (`" -CROX260821C150"`); stripped, then `parse_occ_symbol` (shared with the parser).
- No quantity and no price = cash (money market `SPAXX**`, `Pending activity`). Unresolvable rows are `UNKNOWN`, kept with a warning.
- `Type` (Cash/Margin) is a sub-type, not an account; same symbol on two rows stays two rows.
- A file can list several accounts; `Dashboard(account_number=...)` filters and warns about the rest.

## Closed lots (`closed_lots.py`)

A row is data only if column 3 parses as a date. For short options `date_sold` (STO) precedes `date_acquired` (BTC). `wheel/taxes.py` builds a rough per-ticker cross-check against engine option P/L ("close" within $50 or 15%, else "review"); it is not a reconciliation.

## Reconciliation

`api._reconciliation` checks each priced row against `Amount ($)`: options to the cent, equity rows to half a cent per share (rounded average fill prices). `BALANCED` means model cash equals file cash. Measured before the status filter. `tests/test_integration.py` re-derives this independently from the CSVs.

## Changing ingest

- New broker quirk: add detection in the parser, never a filename switch; add a fixture test in `tests/test_parser.py` / `test_merge.py`.
- New action text: add to `_ACTION_PATTERNS` in priority order; check `benchmark.py`'s classifier if it is a non-trade row.
- `Transaction` is frozen and shared across builds. Never mutate it; keep per-run state in the engine.
