# Strike recommendations: CC TO EXIT and CSP TO ENTER

Two forward-looking calculations, each with exactly **one implementation** and one tooltip card. The authoritative rule list is in the project `CLAUDE.md` ("Project conventions"); this file explains structure and where to change things.

| | CC TO EXIT | CSP TO ENTER |
|---|---|---|
| Module | `wheel/ccexit.py` `calculate_cc_to_exit` | `wheel/cspentry.py` `calculate_csp_to_enter` |
| Scope | one per **wheel** | one per **ticker** |
| Runs in | `_trade_log_entry` (per wheel) | `Dashboard._build_csp_to_enter` (once per price refresh) |
| Payload | wheel fields `cc_to_exit`, `_status`, `_label`, `_card`, `_detail` (`_cc_exit_fields`, `CC_EXIT_FIELDS`) | top-level `csp_to_enter: {TICKER: ...}` (`_csp_to_enter_payload`) |
| Frontend | `ccToExitCell` | `cspToEnterFor` / `cspToEnterCell` |
| Price zones | resistance, **drives the strike** when a zone is above the price (`ccexit.zones_ahead`, middle of the nearest zone), otherwise context only (`resistance_context`) | support, **drives** candidate filtering and ranking (`analyze_support`) |
| Fee | account's own average per call (`Dashboard._cc_exit_fee_model`) | fixed $0.65 (`ccexit.OPTION_FEE_PER_CONTRACT`) |
| Tests | `tests/test_ccexit.py`, `test_resistance.py` | `tests/test_cspentry.py` |

Both pick expirations through `optionsmath.pick_expiration` (target 35 DTE inside 30-45, else closest to 35, flagged `expiry_in_window: false`) via their own `pick_expiration`. Neither reads the other's choice. Delta is Black-Scholes from chain IV (`wheel/optionsmath.py`; see [market-data.md](market-data.md)). Chains come from `Dashboard._option_chains` (cached by ticker and date), so a ticker needing both costs one fetch.

## CC TO EXIT flow

1. Covered shares = 100 x open short calls; uncovered = held - covered (FIFO: calls cover the oldest shares; pre-history counts as oldest).
2. Lot cost of the shares the next call covers; minimum exit = cost x 1.02 (`CC_EXIT_MIN_GAIN_PCT`), rounded up to $0.50.
   - Underwater (stock below the covered lot's breakeven = cost minus the premium that lot already earned per share): the floor is that breakeven rounded up to $0.50, with no 2% cushion. The goal is only to get out even. The card says "Breakeven strike" instead of "Minimum exit strike".
3. Reject strikes below the floor (minimum exit, or breakeven when underwater) and strikes whose lot-level P&L if assigned <= 0:
   `(strike - raw cost) x shares + lot_option_credit + (mid x 100 - fee) x contracts - strike x shares x sale fee rate`.
4. Pick the strike:
   - Underwater: the lowest qualifying strike at or above the breakeven floor. Resistance is not used.
   - Resistance rule (above breakeven only): if a meaningful zone (score >= 40, not yet cleared at top + 2%) sits above the price, the qualifying strike closest to the zone's middle, when one falls inside the zone. No reach limit.
   - Otherwise (no zone, or no qualifying strike inside it): delta closest to 0.30, lower strike on ties. The card says which rule applied and why.
   None -> NO QUALIFYING CC with the failing checks. Never fall back to the stock price.

Sale fee rate = fees/proceeds of the account's latest stock sale; `SALE_FEE_RATE_FALLBACK` if none.

## CSP TO ENTER flow

1. Support zones from ~252 sessions of daily OHLCV (`pricezones.analyze`): swing lows with a real bounce, grouped within one zone width (1.5 x ATR(14), clamped 2.5-6% of price).
2. Zone score 0-100, a relative ranking, never a probability (constants at the top of `pricezones.py` / `cspentry.py`):

   | Factor | Weight | Full credit |
   |---|---|---|
   | touches | 30% | 4 touches |
   | recency | 20% | half-life 63 sessions |
   | bounce size | 20% | capped at max(4 ATR, 2 x minimum bounce) |
   | moving-average confluence (21 EMA, 50/100/200 MA within one zone width) | 15% | 2 averages |
   | touch-day volume vs median | 10% | 0.5x -> 0, 2x -> full |
   | round number | 5% | |

   Missing factors drop out and weights re-normalize. x 0.5 per close-through episode after the first touch; x (0.5 + 0.5 x sessions/126) with under ~6 months of history.
3. Relevant zone: below price, top within 25%, score >= 40, best on score x distance decay. None -> NO QUALIFYING CSP.
4. Candidate puts on its own expiry; hard filters in order: near the zone, usable bid/mid with spread <= 50% of mid, a delta, positive net premium, delta 0.10-0.40, annualized return >= `MIN_ANNUALIZED_RETURN_PCT` (30%), positive effective price.
5. Rank: support strength 35%, delta closeness to 0.25 20% (0 at +/-0.15), return 20% (full at 60%), effective-price discount vs price 15% (full at 15%), strike position vs the zone 10%. None -> NO QUALIFYING CSP with the commonest rejections. Never a % of price.

Delta wording: target 0.25, preferred band 0.20-0.30 (wording only), hard limits 0.10-0.40. Open interest and option volume are shown, never filtered on (no validated threshold; intraday volume is missing early in the session).

`market_data_complete` distinguishes "inputs missing" from "nothing qualified"; Combined merging depends on it.

## Price zones (`wheel/pricezones.py`)

Shared swing-point method for support (lows, bounce) and resistance (highs, pullback). `strike_guidance` in each module rates qualifying strikes only (Support: Above/Near/Inside/Just below/Well below/None found; Resistance: Below/Inside/Just above/Well above/None found). Guidance is advice text; it never rejects or re-ranks.

## Tooltip cards

Each module builds its card next to its calculation (`cspentry.tooltip_card`, `ccexit.tooltip_card`) in the shape documented in `wheel/tooltipcard.py`, every value pre-formatted. The frontend draws both with `tipCardNode` (`setTipCard`) and `.tip-card` CSS. Fixed order: header with worded status badge (QUALIFIES / DOES NOT QUALIFY / UNVERIFIED / ALL SHARES COVERED), selected strike and delta, <= 4 key numbers, <= 3 "Why this strike?" reasons, "If assigned" block, collapsible sections (strike table first), footer. Distance to strike is never called protection or max loss; the midpoint is always an estimate.

## Consumers

Wheel price targets banner (`_build_wheel_targets_banner`, `wheel_target_gap_pct`), Open option positions, CC candidates, CSP candidates, Trade Log card. All copy or look up; none recompute.

## Changing either calculation

- Change it only in its module; add a test there. Update the card builder in the same module so text matches the math.
- If a new payload field is needed, add it to `_cc_exit_payload` / `_csp_to_enter_payload` and, for CC, `CC_EXIT_FIELDS`.
- The fixed CSP fee and one-result-per-ticker rule need the user's approval to change.
