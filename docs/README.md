# Developer docs

Start here before changing the app. Read [architecture.md](architecture.md) first, then the file for the area you are changing. The root `CLAUDE.md` holds the rules that must not drift; these docs explain structure and where things live.

| Doc | Covers |
|---|---|
| [architecture.md](architecture.md) | layers, `Dashboard` / `AccountRegistry` / server, payload keys, data directory, cross-cutting conventions |
| [ingest.md](ingest.md) | CSV parsing, merging overlapping exports, Positions and closed-lots files, reconciliation |
| [engine.md](engine.md) | cycles, legs, lots, rolls, assignments, renames, spread pairing |
| [metrics.md](metrics.md) | P/L, capital, returns, cost basis, time series, how filters work |
| [accounts.md](accounts.md) | account folders, `accounts.json`, the Combined view |
| [net-worth-benchmark.md](net-worth-benchmark.md) | net worth, cash-flow classification, XIRR vs SPY/QQQ |
| [market-data.md](market-data.md) | Yahoo fetchers, caches, fail-soft rules, Black-Scholes Greeks |
| [strike-recommendations.md](strike-recommendations.md) | CC TO EXIT, CSP TO ENTER, support/resistance zones, tooltip cards |
| [planner.md](planner.md) | open positions, candidates and stars, hedges, assignment risk, calendar, workflow |
| [trade-log.md](trade-log.md) | per-wheel ledger, breakevens, profit target, directional card, insights |
| [credit-spreads.md](credit-spreads.md) | Credit Spreads tab: open spreads, scanner, track record |
| [frontend.md](frontend.md) | tabs, state, loading, settings, shared helpers, tooltips, colours, `app.js` map |
| [testing.md](testing.md) | running tests, helpers, rules, which test file covers what |

User guides (written for the person using the app, not for code changes): [guides/periodic-pl.md](guides/periodic-pl.md), [guides/open-spreads.md](guides/open-spreads.md), [guides/spread-opportunities.md](guides/spread-opportunities.md).

## Where to start for a change

| Change | Start in | Also touch |
|---|---|---|
| New broker format quirk | `parser.py` | `test_parser`, `test_integration` |
| Cycle / roll / assignment rule | `engine.py` | every metric downstream; `test_engine` |
| New or changed metric | `metrics.py` | `_combine_*` in `accounts.py`, tooltip text in `app.js`, `test_metrics` |
| New payload field or card | domain module, then `Dashboard.build` in `api.py` | `_combine_*` rule, `app.js` render function, `index.html` card |
| CC TO EXIT / CSP TO ENTER | `ccexit.py` / `cspentry.py` (calc + card together) | payload shaper in `api.py`; never the frontend |
| Planner table column | `_open_position_row` / `_build_*_candidates` in `api.py` | render function in `app.js`, combine rule |
| Credit spreads math or score | `creditspreads.py` / `spreadscanner.py` | bump the API version pair if the payload changes |
| New Yahoo data | `marketdata.py` (fail-soft, cached) | patch it in tests |
| New tab or script | `index.html`, `app.js` `TAB_IDS` / `switchTab` | route in `serve.py`, config snapshot functions |
| Remembered UI setting | `buildConfigSnapshot` + `applyConfigSnapshot` | `queueConfigSave()` on change |

## Keeping docs current

When a change alters a rule, formula, payload key or module responsibility, update the matching doc in the same change. Keep them short: what it is, where it lives, the rule, the trap.
