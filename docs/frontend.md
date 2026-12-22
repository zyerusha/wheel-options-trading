# Frontend

Vanilla JS, no build step, in `wheel/static/`. **The frontend displays; it does not calculate.** Business figures, rounding, statuses and recommendation logic come from the payload. Frontend-only math is limited to presentation (stacking, scaling, the Cash/Unrealized split in `splitAccountValue`, CSP cash sizing).

## Files

| File | Role |
|---|---|
| `index.html` | all tab panels `#tab-<id>` and cards; scripts load in order `tiplayout.js`, `spreads.js`, `spreadscanner.js`, `app.js` |
| `app.js` (~13.7k lines) | state, loading, every Wheel tab, charts, tooltips |
| `tiplayout.js` | `TipLayout` text-tooltip renderer |
| `spreads.js`, `spreadscanner.js` | Credit Spreads tab ([credit-spreads.md](credit-spreads.md)) |
| `styles.css` | tokens, light/dark themes, components |

Helper scripts are IIFEs exporting onto `window`; they use `app.js` globals only at call time. **A new static file needs an explicit route in `wheel/serve.py`** (it serves a fixed list) and a `<script>` before `app.js`.

## Tabs

`TAB_IDS = ['dashboard','planner','realized','tradelog','spreads','tools']`; `switchTab(name)` draws from `state.data` and refetches only if the query changed.

| Tab | Entry | Main cards (render function) |
|---|---|---|
| Dashboard | `render()` | price targets `renderWheelTargets`; tiles `renderTiles`, `renderHedgeBanner`, `renderDashboardInsights`; `drawOpenWheelPl`; `drawCapital` + `drawWheelState`; `drawPnl` + `renderNetWorth`; `drawCashFlow`, `drawPeriodPl`, `drawPpd`; `drawSignedBars`; `drawTickerScatter`; `drawTimeline`; `renderCycles` |
| Planner | `renderPlanner()` | see [planner.md](planner.md) |
| Realized Gains | `renderRealizedGains()` | `renderClosedLotsTable`, `renderRealizedGainsTable` |
| Trade Log | `renderTradeLog()` | see [trade-log.md](trade-log.md) |
| Credit Spreads | `loadSpreads()` / `renderSpreads()` | spreads.js, spreadscanner.js |
| Tools | `renderCapitalProjection()` | capital projection |

## State, loading, settings

- One global `state` (top of `app.js`): `data` (last payload), `tickers`, `start`/`end`, `datePreset`, `account`, `activeTab`, `tradeLogCycleId`, per-table sorts (`openPosSort`, `ccCandSort`, ...), chart modes, `creditSpreads`, `creditSpreadScanner`, `projection`.
- `dashboardQuery()` builds params; `load()` fetches `/api/dashboard`, drops stale responses (`loadGeneration`), sets `state.data`, calls `render()`. Live poll every 15 s (`LIVE_PRICE_POLL_MS`) and on tab visibility.
- Refetch on account, ticker, preset or date changes. Pure re-render (no fetch) for chart modes, sorts, calendar grain, Trade Log pickers, resize.
- Presets: `applyPreset` (`all`, `ytd`, `1y/3y/5y`, `year:YYYY`, day count). Controls wired in `wireFilters()`.
- Persisted UI state: `buildConfigSnapshot` / `applyConfigSnapshot` (validates each field) <-> `GET/POST /api/config` -> `data/config.json`. Call `queueConfigSave()` after changing a saved field; add new saved fields to **both** functions.
- Boot: `boot()` -> load config, wire controls, `refreshDatasets`, `refreshAccounts`, `applyRestoredPreset`, `load`.

## Shared helpers (reuse, don't duplicate)

- DOM/format: `$`, `el`, `svgEl`, `clear`, `cssVar`, `debounce`, `money`, `compactMoney`, `pct`, `signedPct`, `dayLabel`, `longDate`, `parseDay`, `localIso`.
- Tables: `buildTable`, `buildTableInto`, `cellNode` (`{text, title}`), `tileFoot`. Sorting is per table (no shared helper).
- Cells: `tickerLink`, `wheelLink`, `earningsCell`, `ccToExitCell`, `cspToEnterFor` / `cspToEnterCell`, `starWidget`, `statusLabel`, `renderInsights`.
- Charts: `frame`, `timeAxis`, `niceTicks`, `crosshairLayer`, `stackDiverging`, `attachTip`, `toggleChartCard`, `drawSignedBars`.

## Tooltips (rules in CLAUDE.md)

- No native browser tooltips: `adoptTitles` (MutationObserver) moves every `title` into `data-tip`. Keep setting `title` / `setFormula` as usual.
- Hover shows the tip under the pointer (`showHoverTip`); T locks it, T or Esc closes it (`pinTooltip` / `dismissTooltip`); only one open, and nothing else opens while one is locked; charts keep their own hover readout (`showTooltip`, `attachTip`, `crosshairLayer`).
- Text tips: build with `formula(lines)` in the line convention documented at the top of `tiplayout.js`; `TipLayout` lays them out and never changes figures. Custom layouts: `setTipSpec(node, spec)`.
- CSP TO ENTER / CC TO EXIT cards: `setTipCard` / `tipCardNode` with backend-built cards only.
- All share `#tooltip` and `--tip-*` tokens. Text wraps, never truncates.
- Tip content style: equation first, short, options-trader vocabulary.

## Styling

- Tokens on `:root` in `styles.css`; dark mode via `prefers-color-scheme` (unless `data-theme='light'`) and `:root[data-theme='dark']`. Theme toggle saves to config.
- Capital colours, one hue per concept everywhere: put collateral `--series-1` (blue), idle shares `--series-2` (orange), covered-call shares `--series-3` (aqua; strike-estimate band lighter, dashed cap), long debit / spread collateral `--series-4` (yellow), cash `--text-muted`, unrealized `--text-secondary`. Keep `--series-2` and `--series-4` non-adjacent. Gain/loss: `--gain-*`, `--loss-*`.
- `CAPITAL_BANDS` is the single source of capital band names and colours (`CAPITAL_TABLE_HEAD`, `CAPITAL_COMPONENT_LABELS`, `CAPITAL_FORMULA_SUM` derive from it; `WHEEL_STATE_COMPONENTS` mirrors it).
- Status never by colour alone; pair with a word, position or icon.
- Components: `.card` (`header`, `h2`, `.hint`), `.card-subsection`, `.tiles` / `.tile`, `.legend`, `.toggle[aria-pressed]`, `.notice`, `.pos` / `.neg`, `.muted`. Presentation mode: `body.presentation` (`#present`).

## app.js map (approximate lines)

| Lines | Section |
|---|---|
| 1-500 | `state`, saved settings, utilities, formula helpers |
| 500-1080 | tooltip system, tip cards, chart frame, `crosshairLayer` |
| 1080-2150 | Capital deployed, wheel-state donut |
| 2150-4250 | cumulative P/L, cash flow, periodic P/L, open wheel P/L, PPD, signed bars, scatter |
| 4250-5700 | timeline, cycle tables, tiles, notices |
| 5700-6650 | hedges, CC/CSP cells, price targets, net worth, data sources, accounts |
| 6650-7420 | filters, presets, `load`, `switchTab`, Planner and Realized entries |
| 7420-8160 | capital projection (Tools) |
| 8160-10240 | assignment risk, workflow, calendar, open positions, candidates |
| 10240-12960 | Trade Log charts, directional management, Trade Log table |
| 12960-end | `render()`, printing, search, `boot()` |

## Checking UI changes

Tests with Playwright (`tests/test_tooltip_layout.py`, `test_open_spreads_card.py`) skip if it is not installed. For visual checks, run `python -m wheel.serve` and reuse the already-open dashboard tab.
