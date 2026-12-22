# Engine: cycles, legs, lots

`wheel/engine.py` (`build_cycles` -> `WheelEngine`) replays transactions into `Cycle`s. It is pure: same input, same output, no market data.

## Domain model

- **Cycle**: one campaign on one underlying. Opens on the first position, ends when the ticker is flat (no contracts, no shares). Rolls, scaled entries, assignments and later covered calls all stay inside it. No contract-to-contract chaining (real rolls change size).
- **OptionLeg**: one option contract position (`side` SHORT/LONG, `strategy` CSP / COVERED_CALL / LONG_PUT / LONG_CALL, `closes`, `realized_pl`, `open_premium`).
- **ShareLot**: shares with `basis_per_share` (raw tax basis: the buy row's `Amount` per share, commission and fees included; a sale's proceeds are likewise its `Amount` per share, so stock fees land in stock P&L exactly once). `PRE_HISTORY` lots (`basis_known=False`) stand in for shares bought before the export window; their stock P/L is reported as 0 and the cycle is warned. Every sale or call-away takes the oldest shares first (FIFO, Fidelity's default for stocks; `_dispose_shares`): no lot is preferred because its size matches the sale. Limitation: pre-history shares are only inferred when a sale exceeds the known shares, so a fractional pre-history remnant sold later is taken from the oldest known lot instead (QQQ's 0.194 shares in Nov 2025 moves $57 between realized and unrealized; the total is unchanged).
- **Spread**: costing overlay pairing a short and long leg (see below). Never changes P/L.
- **Roll**, **Assignment**: events recorded on the cycle.

`cycle_id` = `<TICKER>-<start year>-<n>`, `n` restarting each year (`_cycle_counter` keyed on `(underlying, year)`). Ids repeat across accounts; the Combined view prefixes them with the account id.

## Cycle kind and status

| `Cycle.kind` | Meaning | `is_wheel` |
|---|---|---|
| `wheel` | sold a CSP or covered call (or took an assignment) | True |
| `directional` | only bought options | False |
| `hold` | bought shares, never wrote an option | False |

Non-wheel cycles count in every P&L total, but wheel ratios (`annualized_wheel_roc_pct`, `net_option_yield_pct`, `profit_per_day`, `win_rate_pct`, ...) are `None` for them and portfolio ratios use wheel cycles only.

Status: `ACTIVE` while anything is open. `NO_ACTIVITY` when flat but resumable. `CLOSED` when terminal.

**Resuming.** A flat ticker re-entered with an option reopens the latest cycle (`_resumable_cycle`) unless: the cycle completed a rotation (stock called away, a `DISPOSE` assignment), the re-entry is in a later calendar year, or the cycle is not a wheel. A bare stock purchase after a flat gap always starts a new cycle.

## Replay rules

- **Intra-day order, three phases per ticker-day:** (1) closes of positions carried from earlier days, (2) opens, (3) closes of positions opened today. This keeps both assignment -> same-day covered call and 0-DTE round trips working.
- **Same-day fills of one contract on one side fold into one leg** (`_apply_open`) before rolls and spreads are detected.
- **Rolls** (`_detect_rolls`): same-day close and reopen, same underlying and right, new expiry not earlier. Quantities need not match. Direction: `OUT`, `UP`, `DOWN`, `OUT_AND_UP`, `OUT_AND_DOWN`.
- **Assignment share legs** (`_settle_assignment`): use the broker's own share row when present (matched on ticker, direction, share count, within a few days); otherwise synthesize at the strike, flagged `synthetic`. Each settlement row is claimed once, tracked in engine-local state.
- **Corporate-action renames**: when a close finds no lot, look for an open lot with the same expiry/right/strike under exactly one other ticker. One match = rename; the old cycle is folded into the new one (`_merge_renamed_cycle`) and the alias is remembered (`_ticker_alias`). Ambiguous = left unmatched.
- **Credit spreads** (`_detect_spreads`): a short and a long leg, same underlying/right/expiry, opened the same day. Pairs down to the smaller quantity. More than one candidate on either side = no pairing plus a cycle warning. Netting holds only while both legs are open.

General rule: **ambiguous means leave unmatched and warn, never guess.**

## Outputs consumed downstream

`build_cycles(transactions) -> (cycles, engine)`. `engine.warnings`, `engine.unmatched_closes`, `engine.unmatched_cash` reach `meta` and reconciliation. Metrics live in [metrics.md](metrics.md).

## Changing the engine

- Add a synthetic-transaction test in `tests/test_engine.py`; run `tests/test_integration.py` against real exports (skips when `data/` lacks them).
- Changes to cycle boundaries ripple into every metric, the Trade Log and CSP candidate history. Check `Cycle.is_wheel` gating.
