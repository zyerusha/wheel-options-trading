/* Credit Spreads tab: Top Opportunities.
 *
 * Display only: every score, rating, reason and number comes from
 * /api/spreads/opportunities (wheel/spreadscanner.py). A filter change asks the
 * server to re-rank the last scan, with no market download; only "Run scan now"
 * and "Refresh top opportunities" download anything.
 *
 * Loaded before app.js and uses its shared helpers at call time. spreads.js
 * calls loadSpreadScanner() whenever the tab loads.
 *
 * Settings: `state.creditSpreadScanner` (saved in data/config.json) holds only
 * what the reader changed; the backend owns every default.
 */
(function (global) {
  'use strict';

  // Must match SCANNER_API_VERSION in wheel/spreadscanner.py.
  const SCANNER_API_VERSION = 2;
  const POLL_WHILE_RUNNING_MS = 1500;
  // Re-ranking is local, but open positions rarely change between price refreshes.
  const BACKGROUND_REFRESH_MS = 30000;
  // The exit rules are the tab's Strategy settings, so both sections agree.
  const MANAGEMENT_KEYS = ['profit_target_pct', 'loss_multiple', 'time_exit_dte'];

  // Every scanner setting, in four groups by what changing it does. `scan: true`
  // marks a setting that decides what gets downloaded, so it needs a new scan.
  // Within a group the settings people change most come first; `divider` starts
  // the less often changed ones.
  const FILTER_GROUPS = [
    {
      key: 'trade',
      title: 'Trade selection',
      kind: 'Hard filters',
      open: true,
      hint: 'A spread that fails any of these is rejected.',
      fields: [
        { key: 'strategy', label: 'Spread type', options: [['BOTH', 'Both'], ['BULL_PUT', 'Bull put'], ['BEAR_CALL', 'Bear call']] },
        { key: 'asset_class', label: 'Stocks or ETFs', options: [['BOTH', 'Both'], ['ETF', 'ETFs only'], ['STOCK', 'Stocks only']] },
        { key: 'min_pop', label: 'Min chance of profit %' },
        { key: 'min_ror', label: 'Min return on risk %', hint: 'Credit ÷ (width - credit). $1.00 on a $5 spread = 25%.' },
        { key: 'min_credit_width', label: 'Min credit / width %', hint: 'Credit ÷ width. $1.00 on a $5 spread = 20%. Set 0 to turn it off.' },
        { key: 'delta_min', label: 'Lowest short delta', hint: 'In delta points: 10 = 0.10.' },
        { key: 'delta_max', label: 'Highest short delta', hint: 'In delta points: 25 = 0.25.' },
        { key: 'dte_min', label: 'DTE from', scan: true },
        { key: 'dte_max', label: 'DTE to', scan: true },
        { divider: 'Less often changed' },
        { key: 'min_ann_ror', label: 'Min annualized return %' },
        { key: 'min_credit', label: 'Min credit $', step: 0.05 },
        { key: 'max_width', label: 'Max width $' },
        { key: 'min_liquidity', label: 'Min liquidity (0-100)' },
        { key: 'min_oi', label: 'Min open interest per leg' },
        { key: 'min_score', label: 'Min score' },
        { key: 'earnings_policy', label: 'Earnings before expiration', options: [['penalize', 'Allow, but lower the score'], ['exclude', 'Reject the trade']] },
      ],
    },
    {
      key: 'ranking',
      title: 'Ranking and presentation',
      kind: 'Ranking',
      hint: 'These decide the order and how many trades can share a ticker or sector. They never reject a trade.',
      fields: [
        { key: 'top_n', label: 'Opportunities shown' },
        { key: 'max_per_ticker', label: 'Most per ticker' },
        { key: 'max_per_sector', label: 'Most per sector' },
        { key: 'dte_pref_min', label: 'Preferred DTE from', scan: true, hint: 'Within a rating, trades inside this range are listed first. Also decides which expirations get downloaded first. Never rejects a trade.' },
        { key: 'dte_pref_max', label: 'Preferred DTE to', scan: true, hint: 'Within a rating, trades inside this range are listed first. Also decides which expirations get downloaded first. Never rejects a trade.' },
      ],
    },
    {
      key: 'risk',
      title: 'Account risk limits',
      kind: 'Risk limits',
      hint: '% of account value, measured by max loss. Going over warns you and lowers the score; it never hides the trade. Buying power is not the same as acceptable risk.',
      fields: [
        { key: 'max_trade_pct', label: 'Max per trade %', step: 0.25 },
        { key: 'max_total_pct', label: 'Max all spreads %' },
        { key: 'max_ticker_pct', label: 'Max per ticker %' },
        { key: 'max_sector_pct', label: 'Max per sector %' },
      ],
    },
    {
      key: 'universe',
      title: 'Scan universe',
      kind: 'New scan',
      hint: 'These decide which tickers get downloaded, so they apply on the next scan.',
      fields: [
        { key: 'min_price', label: 'Stock price from $', scan: true },
        { key: 'max_price', label: 'Stock price to $', scan: true },
        { key: 'min_cap_b', label: 'Min market cap $B', scan: true },
        { key: 'min_vol_m', label: 'Min avg volume (M shares)', scan: true },
        { key: 'max_stocks', label: 'Stocks to scan', scan: true, hint: 'The most actively traded that pass the screen. More takes longer.' },
        { key: 'max_expirations', label: 'Expirations per ticker', scan: true },
        { key: 'etfs', label: 'ETFs', list: true, scan: true, hint: 'Ticker symbols, comma separated.' },
      ],
    },
  ];
  const ALL_FIELDS = FILTER_GROUPS.flatMap((g) => g.fields.filter((f) => f.key));
  const FIELD_KEYS = new Set(ALL_FIELDS.map((f) => f.key));
  const TABLE_COLUMNS = 11;

  const scan = {
    data: null,
    generation: 0,
    lastFetchAt: 0,
    lastAccount: null,
    expanded: new Set(),
    formBuilt: false,
    pollTimer: null,
    autoStarted: false,
    message: null,
  };

  /* ------------------------------------------------------------ settings */

  /** Known keys with plain string values only: config.json isn't hand-edit proof. */
  function sanitizeScannerSettings(raw) {
    const out = {};
    if (!raw || typeof raw !== 'object') return out;
    for (const [key, value] of Object.entries(raw)) {
      if (FIELD_KEYS.has(key) && typeof value === 'string' && value.length <= 300) out[key] = value;
    }
    return out;
  }

  function scannerQuery() {
    const params = new URLSearchParams();
    const account = dashboardQuery().get('account');
    if (account) params.set('account', account);
    for (const [key, value] of Object.entries(state.creditSpreadScanner || {})) params.set(key, value);
    for (const key of MANAGEMENT_KEYS) {
      const value = (state.creditSpreads || {})[key];
      if (value) params.set(key, value);
    }
    return params;
  }

  function changedText(count) {
    return count ? `${count} changed` : '';
  }

  function buildFilterForm() {
    const host = $('scanner-filter-groups');
    clear(host);
    for (const group of FILTER_GROUPS) {
      const section = el('details', { class: 'scanner-filter-group', id: `scanner-group-${group.key}` });
      if (group.open) section.open = true;
      const summary = el('summary');
      summary.appendChild(el('span', { class: 'scanner-group-title' }, group.title));
      summary.appendChild(el('span', { class: 'scanner-tag' }, group.kind));
      summary.appendChild(el('span', { class: 'scanner-changed', id: `scanner-group-${group.key}-changed` }));
      section.appendChild(summary);
      section.appendChild(el('p', { class: 'hint' }, group.hint));
      const grid = el('div', { class: 'spreads-settings' });
      for (const field of group.fields) {
        if (field.divider) {
          grid.appendChild(el('div', { class: 'scanner-divider' }, field.divider));
          continue;
        }
        const wrap = el('div', { class: 'field' });
        const id = `scanner-setting-${field.key}`;
        const label = el('label', { for: id }, field.label);
        if (field.scan && group.kind !== 'New scan') {
          label.appendChild(document.createTextNode(' '));
          label.appendChild(el('span', { class: 'scanner-tag' }, 'New scan'));
        }
        wrap.appendChild(label);
        let input;
        if (field.options) {
          input = el('select', { id });
          for (const [value, text] of field.options) input.appendChild(el('option', { value }, text));
        } else if (field.list) {
          input = el('input', { id, type: 'text' });
        } else {
          input = el('input', { id, type: 'number', step: field.step || 1, inputmode: 'decimal' });
        }
        if (field.hint) input.title = field.hint;
        input.addEventListener('change', () => {
          const typed = input.value.trim();
          const overrides = { ...(state.creditSpreadScanner || {}) };
          if (typed === '') delete overrides[field.key];
          else overrides[field.key] = typed;
          state.creditSpreadScanner = overrides;
          queueConfigSave();
          loadSpreadScanner();
        });
        wrap.appendChild(input);
        grid.appendChild(wrap);
      }
      section.appendChild(grid);
      host.appendChild(section);
    }
    const reset = el('button', { class: 'toggle', type: 'button' }, 'Reset to defaults');
    reset.addEventListener('click', () => {
      state.creditSpreadScanner = {};
      queueConfigSave();
      loadSpreadScanner();
    });
    host.appendChild(reset);
    scan.formBuilt = true;
  }

  function renderFilters(data) {
    if (!scan.formBuilt) buildFilterForm();
    for (const field of ALL_FIELDS) {
      const input = $(`scanner-setting-${field.key}`);
      const value = data.settings[field.key];
      if (input && document.activeElement !== input && value !== undefined) {
        input.value = field.list ? value.join(', ') : String(value);
      }
    }
    // "Changed" counts what the reader set, so Reset to defaults has something to say.
    const overrides = state.creditSpreadScanner || {};
    let total = 0;
    for (const group of FILTER_GROUPS) {
      const count = group.fields.filter((f) => f.key && f.key in overrides).length;
      total += count;
      $(`scanner-group-${group.key}-changed`).textContent = changedText(count);
    }
    $('scanner-filters-changed').textContent = changedText(total);
    const notes = $('scanner-settings-warnings');
    clear(notes);
    if (data.settings_warnings.length) {
      const notice = el('div', { class: 'notice' });
      notice.appendChild(el('strong', {}, 'Some settings were not used. '));
      notice.appendChild(document.createTextNode(data.settings_warnings.join(' ')));
      notes.appendChild(notice);
      $('scanner-filters').open = true;
    }
  }

  /* ------------------------------------------------------------ loading */

  async function loadSpreadScanner({ background = false } = {}) {
    const account = dashboardQuery().get('account');
    const sameAccount = account === scan.lastAccount;
    if (background && sameAccount && Date.now() - scan.lastFetchAt < BACKGROUND_REFRESH_MS) return;
    const generation = ++scan.generation;
    scan.lastFetchAt = Date.now();
    scan.lastAccount = account;
    try {
      const response = await fetch('/api/spreads/opportunities?' + scannerQuery().toString());
      if (response.status === 404) throw new Error('old server');
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || 'HTTP ' + response.status);
      if (data.api_version !== SCANNER_API_VERSION) throw new Error('old server');
      if (generation !== scan.generation) return;
      scan.data = data;
      renderScanner();
      schedulePoll(data);
      // The first look at the tab starts the research; after that only a click does.
      if (!data.has_results && !data.scan.running && !data.scan.error && !scan.autoStarted) {
        scan.autoStarted = true;
        startScan('full');
      }
    } catch (error) {
      if (generation !== scan.generation) return;
      const host = $('scanner-status');
      clear(host);
      const notice = el('div', { class: 'notice err' });
      notice.appendChild(el('strong', {}, 'Could not load opportunities. '));
      notice.appendChild(
        document.createTextNode(
          error.message === 'old server'
            ? 'The dashboard server is running older code than this page. Stop it and run python -m wheel.serve again, then reload.'
            : error.message
        )
      );
      host.appendChild(notice);
    }
  }

  function schedulePoll(data) {
    if (scan.pollTimer) clearTimeout(scan.pollTimer);
    scan.pollTimer = null;
    if (data.scan.running && !$('tab-spreads').hidden) {
      scan.pollTimer = setTimeout(() => loadSpreadScanner(), POLL_WHILE_RUNNING_MS);
    }
  }

  async function startScan(mode) {
    const params = scannerQuery();
    params.set('mode', mode);
    try {
      const response = await fetch('/api/spreads/scan?' + params.toString(), { method: 'POST' });
      const reply = await response.json();
      if (!response.ok) throw new Error(reply.error || 'HTTP ' + response.status);
      scan.message = reply.started ? null : reply.message;
    } catch (error) {
      scan.message = 'Could not start the scan: ' + error.message;
    }
    await loadSpreadScanner();
  }

  /* ------------------------------------------------------------ helpers */

  const usd = (value) => money(value, { cents: true });
  const usdWhole = (value) => money(value);
  const strikeText = (row) => `${row.short_strike}/${row.long_strike}`;
  const clockTime = (iso) => new Date(iso).toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit' });
  const RATING_KIND = { Excellent: 'ok', 'Very Good': 'ok', Good: 'unknown', Watch: 'review', Rejected: 'fail' };

  function shortDay(iso) {
    return iso && iso.slice(0, 4) === String(new Date().getFullYear()) ? dayLabel(iso) : longDate(iso);
  }

  function ratingBadge(rating) {
    return el('span', { class: `badge spread-status ${RATING_KIND[rating] || 'unknown'}` }, rating);
  }

  /** Spread type as a badge: its own colour and an arrow for the direction the
   *  trade needs, so the two types differ by more than colour. */
  function strategyBadge(row) {
    const bull = row.strategy === 'BULL_PUT';
    return el('span', { class: `badge strategy-badge ${bull ? 'bull-put' : 'bear-call'}` }, `${bull ? '▲' : '▼'} ${row.strategy_label}`);
  }

  function factsList(rows) {
    const list = el('dl', { class: 'scanner-facts' });
    for (const [name, value, tip, valueClass] of rows) {
      const term = el('dt', {}, name);
      const detail = el('dd', { class: valueClass || null }, value === null || value === undefined ? '—' : String(value));
      if (tip) setFormula(detail, tip);
      list.appendChild(term);
      list.appendChild(detail);
    }
    return list;
  }

  function bullets(items) {
    const list = el('ul', { class: 'hint-list' });
    items.forEach((text) => list.appendChild(el('li', {}, text)));
    return list;
  }

  function detailSection(title, ...children) {
    const section = el('section', { class: 'scanner-detail-section' });
    section.appendChild(el('h4', {}, title));
    children.filter(Boolean).forEach((child) => section.appendChild(child));
    return section;
  }

  /** A section with a table or chart that needs the panel's full width. */
  function wide(section) {
    section.classList.add('wide');
    return section;
  }

  /* ------------------------------------------------------------ status */

  /** Progress, problems and what to do about them. Counts live in the summary
   *  and in "Ticker universe and scan coverage". */
  function renderStatus(data) {
    const host = $('scanner-status');
    clear(host);
    const s = data.scan;
    if (s.running) {
      const count = s.total ? ` (${s.done.toLocaleString()} of ${s.total.toLocaleString()})` : '';
      const progress = el('div', { class: 'scanner-progress' });
      progress.appendChild(el('strong', {}, `${s.stage}${count}`));
      if (s.total) {
        const bar = el('progress', { max: String(s.total), value: String(s.done) });
        bar.setAttribute('aria-label', 'Scan progress');
        progress.appendChild(bar);
      }
      host.appendChild(progress);
    } else if (!s.last_scan_at) {
      host.appendChild(el('p', { class: 'hint' }, 'No scan yet.'));
    }
    const notices = [];
    if (s.error) notices.push(['err', s.error]);
    if (scan.message) notices.push(['', scan.message]);
    if (data.rescan_needed) notices.push(['', 'You changed what to scan. These results still use the old settings until you run a new scan.']);
    const counted = data.quote_counts || {};
    if ((counted.STALE || 0) + (counted.UNAVAILABLE || 0) > 0) {
      notices.push(['', 'Some quotes are old, usually because the market is closed. Those trades are held at Watch and are not actionable: run a scan during market hours before acting.']);
    }
    if ((data.warnings || []).length) notices.push(['', 'Some data could not be loaded: ' + data.warnings.join(' ')]);
    for (const [kind, text] of notices) host.appendChild(el('div', { class: `notice ${kind}` }, text));

    const running = Boolean(s.running);
    $('scanner-run').disabled = running;
    $('scanner-refresh').disabled = running || !data.has_results;
  }

  /* ------------------------------------------------------------ summary */

  function stat(label, value, foot, { warn = false, tip = null, valueClass = '' } = {}) {
    const box = el('div', { class: `scanner-stat${warn ? ' warn' : ''}` });
    box.appendChild(el('div', { class: 'label' }, label));
    box.appendChild(el('div', { class: `value ${valueClass}` }, value));
    if (foot) box.appendChild(el('div', { class: 'foot' }, foot));
    if (tip) setFormula(box, tip);
    return box;
  }

  /** Listed rows by quote state, in the backend's words, best first. */
  function quoteSummary(rows) {
    const order = ['Live', 'Delayed', 'Cached', 'Old', 'Unavailable'];
    const counts = {};
    rows.forEach((row) => { counts[row.quote_word] = (counts[row.quote_word] || 0) + 1; });
    const parts = order.filter((word) => counts[word]).map((word) => `${counts[word]} ${word.toLowerCase()}`);
    const old = (counts.Old || 0) + (counts.Unavailable || 0);
    let foot = "Yahoo's free option quotes are delayed, never live.";
    if (old) foot = 'Old quotes are not actionable. Scan during market hours.';
    else if (counts.Cached) foot = 'Use Refresh top opportunities before acting.';
    return { text: parts.join(', ') || '—', foot, warn: Boolean(old || counts.Cached) };
  }

  function riskSummary(exposure) {
    if (!exposure) return null;
    if (exposure.account_value === null) {
      return { value: usdWhole(exposure.total.used), foot: 'Max loss of open spreads. No account value, so no limits are checked.', warn: false };
    }
    const over = [exposure.total, ...exposure.tickers, ...exposure.sectors].filter((row) => row.over).map((row) => row.name);
    return {
      value: `${usdWhole(exposure.total.used)} of ${usdWhole(exposure.total.limit)}`,
      foot: over.length ? `Over a limit: ${over.join(', ')}` : 'Max loss of open spreads; within your limits.',
      warn: over.length > 0,
    };
  }

  function renderSummary(data) {
    const host = $('scanner-summary');
    clear(host);
    const s = data.scan;
    if (!s.last_scan_at) return;
    const rows = data.opportunities || [];
    const checked = s.verified_at ? ` Top quotes checked ${clockTime(s.verified_at)}.` : '';
    host.appendChild(stat('Last scan', clockTime(s.last_scan_at), `Took ${Math.round(s.duration_seconds)} sec.${checked}`));
    host.appendChild(stat('Qualified', (data.qualified ?? 0).toLocaleString(), `Showing the best ${rows.length}.`, {
      tip: 'Spreads that pass every hard filter and your minimum score, counting one width per short strike.',
    }));
    const attention = rows.filter((row) => row.needs_attention).length;
    host.appendChild(stat('Need attention', String(attention), attention ? 'Warnings or quotes to check before acting.' : 'No warnings on the listed trades.', { warn: attention > 0 }));
    const quotes = quoteSummary(rows);
    host.appendChild(stat('Quotes', quotes.text, quotes.foot, { warn: quotes.warn }));
    const risk = riskSummary(data.exposure);
    if (risk) host.appendChild(stat('Your spread risk', risk.value, risk.foot, { warn: risk.warn, valueClass: 'neg' }));
  }

  /* ------------------------------------------------------------ top list */

  const QUOTE_KIND = { Live: 'ok', Delayed: 'ok', Cached: 'review', Old: 'fail', Unavailable: 'fail' };

  /** What the reader can do with this row's prices, in words. */
  function quoteStatusText(row) {
    if (row.quote_actionable) {
      const count = row.attention.length;
      return count ? `${count} warning${count === 1 ? '' : 's'}` : 'Quotes current';
    }
    return row.quote_word === 'Cached' ? 'Refresh first' : 'Not actionable';
  }

  /** The line under a row: why it qualifies, why its rating, what to check. */
  function rowNotes(row) {
    const td = el('td', { class: 'left', colspan: String(TABLE_COLUMNS) });
    const line = (label, text, cls = '') => {
      const div = el('div', { class: `scanner-note ${cls}` });
      div.appendChild(el('strong', {}, `${label}: `));
      div.appendChild(document.createTextNode(text));
      td.appendChild(div);
    };
    line('Qualifies', row.reasons.length ? row.reasons.join(' ') : 'It clears your rules, but no part of it stands out.');
    if (row.rating_capped) line('Rating', row.rating_reason);
    if (row.attention.length) {
      // Risks come first, so the line shows the worst item and takes its colour:
      // red for a risk to the trade, amber for missing data.
      const first = row.attention[0];
      const more = row.attention.length - 1;
      line('Check first', first.text + (more ? ` Plus ${more} more in the details.` : ''), first.severity === 'risk' ? 'risk' : 'data');
    }
    return td;
  }

  function renderTop(data) {
    const host = $('scanner-top');
    clear(host);
    if (!data.has_results) {
      if (!data.scan.running) host.appendChild(el('p', { class: 'hint' }, 'Run a scan to see the best trades right now.'));
      return;
    }
    const rows = data.opportunities;
    if (!rows.length) {
      host.appendChild(
        el('p', { class: 'hint' }, 'No spread passes your rules right now. That is a real answer: open "Why trades were rejected" below to see what stopped them, or loosen a filter.')
      );
      return;
    }
    const table = el('table', { class: 'spreads-table scanner-table' });
    const thead = el('thead');
    const headRow = el('tr');
    ['Rank', 'Ticker', 'Type', 'Strikes', 'Expires', 'Credit', 'Chance of profit (est.)', 'Return on risk', 'Max profit', 'Max loss', 'Status'].forEach(
      (label, index) => headRow.appendChild(el('th', { class: index < 2 ? 'left' : '' }, label))
    );
    thead.appendChild(headRow);
    table.appendChild(thead);
    const tbody = el('tbody');
    for (const row of rows) {
      const open = scan.expanded.has(row.id);
      const stale = !row.quote_actionable && row.quote_word !== 'Cached';
      // An opened trade's three rows (row, note line, analysis) share one
      // background so they read as one block.
      const group = open ? ' is-open' : '';
      const tr = el('tr', { class: `scanner-row has-detail${stale ? ' stale' : ''}${group}`, tabindex: '0', 'aria-expanded': String(open) });
      const toggle = () => {
        if (scan.expanded.has(row.id)) scan.expanded.delete(row.id);
        else scan.expanded.add(row.id);
        renderTop(scan.data);
      };
      tr.addEventListener('click', (event) => {
        if (!event.target.closest('a,button')) toggle();
      });
      tr.addEventListener('keydown', (event) => {
        if (event.target === tr && (event.key === 'Enter' || event.key === ' ')) {
          event.preventDefault();
          toggle();
        }
      });
      const cell = (primary, sub, { left = false, tip = null, valueClass = '' } = {}) => {
        const td = el('td', { class: `${left ? 'left' : 'num'} ${valueClass}`.trim() });
        if (primary instanceof Node) td.appendChild(primary);
        else td.appendChild(el('div', {}, primary));
        if (sub) td.appendChild(el('div', { class: 'sub' }, sub));
        if (tip) setFormula(td, tip);
        tr.appendChild(td);
      };
      const rating = el('div', { class: 'scanner-rank' });
      rating.appendChild(el('strong', {}, `#${row.rank}`));
      rating.appendChild(ratingBadge(row.rating));
      cell(rating, null, { left: true, tip: `${row.rating_reason}\n\nOpen the row to see exactly how the score was built.` });
      cell(tickerLink(row.ticker), row.is_etf ? 'ETF' : row.sector || 'Sector unknown', { left: true, tip: row.name });
      cell(strategyBadge(row));
      cell(strikeText(row), `${usd(row.width)} wide`);
      cell(shortDay(row.expiry), `${row.dte} DTE${row.dte_in_preferred ? '' : ', outside preferred'}`);
      cell(usd(row.credit), `${pct(row.credit_pct_of_width)} of width`, { tip: formula([
        'Credit = short bid - long ask',
        `= ${usd(row.short_leg.bid)} - ${usd(row.long_leg.ask)}`,
        `= ${usd(row.credit)}`,
        '',
        'Credit / width = credit ÷ width',
        `= ${usd(row.credit)} ÷ ${usd(row.width)}`,
        `= ${pct(row.credit_pct_of_width)}`,
        '',
        `Midpoint credit (estimate of a better fill): ${usd(row.credit_mid)}`,
      ]) });
      cell(pct(row.pop_pct, 0), null, { tip: row.pop_model_note });
      cell(pct(row.ror_pct), null, { tip: formula([
        'Return on risk = credit ÷ (width - credit)',
        `= ${usd(row.credit)} ÷ (${usd(row.width)} - ${usd(row.credit)})`,
        `= ${pct(row.ror_pct)}`,
      ]) });
      cell(usd(row.max_profit), null, { valueClass: 'pos', tip: formula([
        'Max profit = credit × 100',
        `= ${usd(row.credit)} × 100`,
        `= ${usd(row.max_profit)}`,
        '  The premium you keep if both legs expire worthless, before fees.',
      ]) });
      cell(usd(row.max_loss), null, { valueClass: 'neg', tip: formula([
        'Max loss = (width - credit) × 100',
        `= (${usd(row.width)} - ${usd(row.credit)}) × 100`,
        `= ${usd(row.max_loss)}`,
        '  Per spread, before fees.',
      ]) });
      const status = el('span', { class: `badge spread-status ${QUOTE_KIND[row.quote_word] || 'unknown'}` }, `${row.quote_word} quote`);
      cell(status, quoteStatusText(row), { tip: row.quote_label });
      tbody.appendChild(tr);

      const notes = el('tr', { class: `spread-detail${stale ? ' stale' : ''}${group}` });
      notes.appendChild(rowNotes(row));
      tbody.appendChild(notes);
      if (open) {
        const detailRow = el('tr', { class: 'scanner-detail-row is-open' });
        const td = el('td', { class: 'left', colspan: String(TABLE_COLUMNS) });
        detailRow.appendChild(td);
        tbody.appendChild(detailRow);
        td.appendChild(detailPanel(row));
      }
    }
    table.appendChild(tbody);
    host.appendChild(table);
    // Charts measure their container, so they draw once the table is in the page.
    for (const row of rows) {
      if (scan.expanded.has(row.id)) drawPriceChart(row);
    }
  }

  /* ------------------------------------------------------------ expanded analysis */

  function detailPanel(row) {
    const panel = el('div', { class: 'scanner-detail' });
    const m = row.management;
    const chartHost = el('div', { class: 'scanner-chart' });
    const svg = svgEl('svg', { id: chartId(row), role: 'img', 'aria-label': `${row.ticker} daily closing prices with this spread's strikes` });
    chartHost.appendChild(svg);
    panel.appendChild(wide(detailSection('Summary', el('p', {}, row.explanation), el('p', { class: 'hint' }, row.rating_reason))));
    panel.appendChild(wide(detailSection(`${row.ticker} price, last ${row.chart.length} sessions`, chartHost, row.history_note ? el('p', { class: 'hint' }, row.history_note) : null)));

    panel.appendChild(detailSection('Trade', factsList([
      ['Price', `${usd(row.spot)}, ${row.distance_pct}% from the short strike`],
      ['Breakeven at expiration', usd(row.breakeven)],
      ['Credit, conservative', usd(row.credit)],
      ['Credit at midpoint (estimate)', usd(row.credit_mid)],
      ['Credit / width', pct(row.credit_pct_of_width), 'Credit ÷ width. Not the same as return on risk, which divides by width - credit.'],
      ['Max profit', usd(row.max_profit), null, 'pos'],
      ['Max loss', usd(row.max_loss), null, 'neg'],
      ['Return on risk', pct(row.ror_pct)],
      ['Annualized return', pct(row.annualized_ror_pct, 0), formula([
        'Annualized = return on risk × 365 ÷ DTE',
        `= ${pct(row.ror_pct)} × 365 ÷ ${row.dte}`,
        `= ${pct(row.annualized_ror_pct, 0)}`,
        '  Simple, not compounded. Short DTE inflates it, so it is never the only ranking input.',
      ])],
      ['Short delta', `${row.short_delta.toFixed(1)} (${(row.short_delta / 100).toFixed(3)})`],
      ['Fees to open, close', `${usd(row.open_fees)}, ${usd(row.round_trip_fees - row.open_fees)}`],
      ['Suggested contracts', row.suggested_contracts],
    ])));

    const impact = riskImpactSection(row);
    if (impact) panel.appendChild(impact);

    panel.appendChild(detailSection('Odds and value', factsList([
      ['Chance of profit (model)', row.pop_pct === null ? 'Unavailable' : pct(row.pop_pct, 0), row.pop_model_note],
      ['Rough check: 1 - delta', pct(row.pop_delta_pct, 0), 'Looks at the short strike only, not the breakeven, so it is just a cross-check.'],
      ['Broker probability', 'Not available from Yahoo'],
      ['Chance of touching the short strike', row.touch_pct === null ? 'Unavailable' : `About ${pct(row.touch_pct, 0)}`, 'Rough rule: about twice the chance of finishing past the short strike.'],
      ['Expected value per spread', row.expected_value === null ? 'Unavailable' : usd(row.expected_value), formula([
        'EV = chance of profit × max profit - chance of loss × max loss - fees',
        `Fees: ${usd(row.round_trip_fees)} to open and close`,
      ])],
    ]), el('p', { class: 'hint' }, row.expected_value_note)));

    const zoneText = (zones, name) => zones.length
      ? zones.map((z) => `${z.text} (strength ${z.score}, ${z.touches} touch${z.touches === 1 ? '' : 'es'})`).join('; ')
      : `No clear ${name} level found`;
    const ma = row.moving_averages;
    panel.appendChild(detailSection('Technicals', el('p', {}, row.technical_text), factsList([
      ['Support', zoneText(row.support, 'support')],
      ['Resistance', zoneText(row.resistance, 'resistance')],
      ['20-day average', ma ? usd(ma.ma20) : null],
      ['50-day average', ma ? usd(ma.ma50) : null],
      ['200-day average', ma ? usd(ma.ma200) : null],
    ])));

    panel.appendChild(detailSection('Volatility and events', factsList([
      ['Implied volatility', pct(row.iv_pct)],
      ['30-day realized volatility', pct(row.realized_vol_pct)],
      ['IV rank', 'Unavailable', row.iv_rank_note],
      ['Next earnings', row.is_etf ? 'None (ETF)' : row.earnings_date ? `${longDate(row.earnings_date)}${row.earnings_in_window ? ', before expiration' : ', after expiration'}` : 'Unknown'],
    ]), el('p', { class: 'hint' }, 'Only earnings are tracked: Yahoo has no feed for other scheduled events.')));

    panel.appendChild(detailSection('When to close', factsList([
      [`Take profit at ${m.profit_target_pct}%`, `Close for ${usd(m.target_debit)} or less, keeping ${usd(m.target_profit)} before fees`],
      ['Risk alert', `Cost to close reaches ${usd(m.loss_trigger)} (${m.loss_multiple}× credit), a loss of ${usd(m.loss_at_trigger)} before fees`],
      ['Review date', `${longDate(m.review_date)} (${m.review_dte} DTE)`],
    ]), el('p', { class: 'hint' }, m.strike_warning)));

    const legs = el('table', { class: 'spreads-table' });
    const legHead = el('tr');
    ['Leg', 'Strike', 'Bid', 'Ask', 'Mid', 'IV', 'Open interest', "Today's volume"].forEach((h, i) => legHead.appendChild(el('th', { class: i ? '' : 'left' }, h)));
    const legHeadWrap = el('thead');
    legHeadWrap.appendChild(legHead);
    legs.appendChild(legHeadWrap);
    const legBody = el('tbody');
    for (const [name, leg] of [['Sell', row.short_leg], ['Buy', row.long_leg]]) {
      const tr = el('tr');
      [name, leg.strike, usd(leg.bid), usd(leg.ask), usd(leg.mid), pct(leg.iv_pct),
        leg.open_interest === null ? '—' : leg.open_interest.toLocaleString(),
        leg.volume === null ? '—' : leg.volume.toLocaleString(),
      ].forEach((value, i) => tr.appendChild(el('td', { class: i ? 'num' : 'left' }, String(value))));
      legBody.appendChild(tr);
    }
    legs.appendChild(legBody);
    panel.appendChild(wide(detailSection('Option quotes', legs, el('p', { class: 'hint' }, row.quote_label), bullets(row.liquidity_notes))));

    const scoreTable = el('table', { class: 'spreads-table' });
    const scoreHead = el('thead');
    const scoreHeadRow = el('tr');
    ['Part of the score', 'Points', 'Why'].forEach((h, i) => scoreHeadRow.appendChild(el('th', { class: i === 1 ? '' : 'left' }, h)));
    scoreHead.appendChild(scoreHeadRow);
    scoreTable.appendChild(scoreHead);
    const scoreBody = el('tbody');
    for (const c of row.components) {
      const tr = el('tr');
      const label = el('td', { class: 'left' }, c.label);
      setFormula(label, c.how);
      tr.appendChild(label);
      tr.appendChild(el('td', { class: 'num' }, `${c.points.toFixed(1)} of ${c.weight}`));
      tr.appendChild(el('td', { class: 'left spread-why' }, c.detail));
      scoreBody.appendChild(tr);
    }
    for (const p of row.penalties) {
      const tr = el('tr');
      tr.appendChild(el('td', { class: 'left' }, p.label));
      tr.appendChild(el('td', { class: 'num neg' }, `less ${p.points.toFixed(1)}`));
      tr.appendChild(el('td', { class: 'left spread-why' }, p.detail));
      scoreBody.appendChild(tr);
    }
    const total = el('tr', { class: 'scanner-score-total' });
    total.appendChild(el('td', { class: 'left' }, 'Score'));
    total.appendChild(el('td', { class: 'num' }, row.score.toFixed(1)));
    total.appendChild(el('td', { class: 'left spread-why' }, `Rating: ${row.rating}. ${row.rating_reason}`));
    scoreBody.appendChild(total);
    scoreTable.appendChild(scoreBody);
    panel.appendChild(wide(detailSection('How the score was built', scoreTable)));

    panel.appendChild(detailSection('Why it qualifies', row.reasons.length ? bullets(row.reasons) : el('p', { class: 'hint' }, 'It clears your rules, but no part of it stands out.')));
    panel.appendChild(detailSection('Risks and warnings', bullets(row.risks)));

    const actions = el('div', { class: 'scanner-actions' });
    const send = el('button', { class: 'toggle', type: 'button' }, 'Send to Check a spread');
    send.addEventListener('click', () => {
      global.checkSpreadFromScanner({
        ticker: row.ticker,
        expiry: row.expiry,
        strategy: row.strategy,
        short: String(row.short_strike),
        long: String(row.long_strike),
      });
    });
    actions.appendChild(send);
    actions.appendChild(el('span', { class: 'hint' }, 'Tests it against your Strategy settings, which may be stricter. This never places an order.'));
    panel.appendChild(actions);
    return panel;
  }

  /** One contract of this trade against each risk limit, from the backend's own limit checks. */
  function riskImpactSection(row) {
    if (!row.risk_impact) return null;
    const rows = row.risk_impact.map((check) => {
      const label = check.kind === 'ticker' || check.kind === 'sector' ? `In ${check.name}` : check.name;
      const amount = check.kind === 'trade'
        ? `${usd(check.with_trade)} max loss`
        : `${usdWhole(check.open_before)} open, ${usdWhole(check.with_trade)} with this trade`;
      const limit = check.limit === null
        ? 'no limit: account value unknown'
        : `limit ${usdWhole(check.limit)} (${check.limit_pct}%)${check.over ? ', OVER LIMIT' : ''}`;
      return [label, `${amount}; ${limit}`];
    });
    return detailSection('Account risk impact, one contract', factsList(rows),
      el('p', { class: 'hint' }, 'Measured by max loss. Going over a limit lowers the score and adds a warning; it never hides the trade.'));
  }

  function chartId(row) {
    return 'scanner-chart-' + row.id.replace(/[^A-Za-z0-9]/g, '-');
  }

  /** One series, so no legend: the section title names it and the reference
   *  lines carry their own labels. Colours follow the app's chart tokens. */
  function drawPriceChart(row) {
    const svg = $(chartId(row));
    if (!svg || !row.chart.length) return;
    clear(svg);
    const points = row.chart;
    const closes = points.map((p) => p.close);
    const zone = (row.strategy === 'BULL_PUT' ? row.support : row.resistance)[0] || null;
    const levels = [
      { value: row.short_strike, label: `Short ${row.short_strike}` },
      { value: row.long_strike, label: `Long ${row.long_strike}` },
    ];
    const all = [...closes, ...levels.map((l) => l.value), ...(zone ? [zone.low, zone.high] : [])];
    const span = Math.max(...all) - Math.min(...all) || 1;
    const margin = { top: 12, right: 72, bottom: 26, left: 58 };
    const width = chartWidth(svg, 280);
    const height = 220;
    const { group, plotWidth, plotHeight, y } = frame(svg, {
      width, height, margin, yMin: Math.min(...all) - span * 0.05, yMax: Math.max(...all) + span * 0.05,
    });
    const x = (index) => margin.left + (points.length > 1 ? (index / (points.length - 1)) * plotWidth : plotWidth / 2);
    if (zone) {
      group.appendChild(svgEl('rect', {
        x: margin.left, width: plotWidth, y: y(zone.high), height: Math.max(1, y(zone.low) - y(zone.high)),
        fill: cssVar('--accent-soft'),
      }));
      group.appendChild(svgEl('text', { x: margin.left + 6, y: y(zone.high) + 12, class: 'tick-label' }, row.strategy === 'BULL_PUT' ? 'Support' : 'Resistance'));
    }
    // Keep the two strike labels from landing on each other when strikes are close.
    const labelY = levels.map((l) => y(l.value) + 4);
    if (Math.abs(labelY[0] - labelY[1]) < 13) {
      const shortIsHigher = labelY[0] < labelY[1];
      const middle = (labelY[0] + labelY[1]) / 2;
      labelY[0] = middle + (shortIsHigher ? -7 : 7);
      labelY[1] = middle + (shortIsHigher ? 7 : -7);
    }
    levels.forEach((level, index) => {
      group.appendChild(svgEl('line', {
        x1: margin.left, x2: margin.left + plotWidth, y1: y(level.value), y2: y(level.value),
        stroke: cssVar('--text-muted'), 'stroke-width': 1, 'stroke-dasharray': index ? '2 3' : '5 3',
      }));
      group.appendChild(svgEl('text', { x: margin.left + plotWidth + 6, y: labelY[index], class: 'tick-label' }, level.label));
    });
    const path = points.map((p, i) => `${i ? 'L' : 'M'}${x(i).toFixed(1)},${y(p.close).toFixed(1)}`).join(' ');
    group.appendChild(svgEl('path', {
      d: path, fill: 'none', stroke: cssVar('--series-1'), 'stroke-width': 2, 'stroke-linejoin': 'round', 'stroke-linecap': 'round',
    }));
    const yBase = margin.top + plotHeight + 16;
    group.appendChild(svgEl('text', { class: 'tick-label', x: margin.left, y: yBase }, dayLabel(points[0].day)));
    group.appendChild(svgEl('text', { class: 'tick-label', x: margin.left + plotWidth, y: yBase, 'text-anchor': 'end' }, dayLabel(points[points.length - 1].day)));
    const dot = svgEl('circle', { r: 4, fill: cssVar('--series-1'), opacity: 0 });
    group.appendChild(dot);
    const indexed = points.map((p, i) => ({ ...p, i }));
    crosshairLayer(svg, group, { margin, plotWidth, plotHeight, width }, indexed, (p) => x(p.i), {
      label: `${row.ticker} closing price by day. Arrow keys step through dates.`,
      onIndex: (index, at) => {
        const point = indexed[index];
        dot.setAttribute('cx', x(point.i));
        dot.setAttribute('cy', y(point.close));
        dot.setAttribute('opacity', 1);
        showTooltip(at, longDate(point.day), [{ label: 'Close', value: usd(point.close) }]);
      },
      onLeave: () => dot.setAttribute('opacity', 0),
    });
  }

  /* ------------------------------------------------------------ behind the results */

  /** A diagnostics section's title with a short count, so it can say something while closed. */
  function setSummary(cardId, title, extra) {
    const summary = $(cardId).querySelector('summary');
    summary.textContent = extra ? `${title} (${extra})` : title;
  }

  function emptyNote(host, text) {
    host.appendChild(el('p', { class: 'hint' }, text));
  }

  function renderAlso(data) {
    const host = $('scanner-also');
    clear(host);
    const rows = data.also_considered || [];
    setSummary('scanner-also-card', 'Also considered', rows.length ? rows.length.toLocaleString() : '');
    if (!data.has_results) return emptyNote(host, 'Run a scan first.');
    if (!rows.length) return emptyNote(host, 'No other ticker qualified. Other strikes on tickers already listed are left out.');
    host.appendChild(el('p', { class: 'hint' }, 'Trades that qualified but were left off by the list size or the per-ticker and per-sector limits. One row per ticker and spread type.'));
    const table = el('table', { class: 'spreads-table' });
    const head = el('thead');
    const headRow = el('tr');
    ['Trade', 'Expires', 'Credit', 'Chance of profit (est.)', 'Return on risk', 'Rating', 'Why it is not listed'].forEach((h, i) => headRow.appendChild(el('th', { class: i === 0 || i === 6 ? 'left' : '' }, h)));
    head.appendChild(headRow);
    table.appendChild(head);
    const body = el('tbody');
    for (const row of rows) {
      const tr = el('tr');
      const trade = el('td', { class: 'left' }, `${row.ticker} ${strikeText(row)} `);
      trade.appendChild(strategyBadge(row));
      tr.appendChild(trade);
      tr.appendChild(el('td', { class: 'num' }, `${shortDay(row.expiry)}, ${row.dte} DTE`));
      const credit = el('td', { class: 'num' }, usd(row.credit));
      credit.appendChild(el('div', { class: 'sub' }, `${pct(row.credit_pct_of_width)} of width`));
      tr.appendChild(credit);
      tr.appendChild(el('td', { class: 'num' }, pct(row.pop_pct, 0)));
      tr.appendChild(el('td', { class: 'num' }, pct(row.ror_pct)));
      const rating = el('td', { class: 'num' }, `${row.rating}, ${row.score.toFixed(0)}`);
      setFormula(rating, row.rating_reason);
      tr.appendChild(rating);
      tr.appendChild(el('td', { class: 'left spread-why' }, row.reason));
      body.appendChild(tr);
    }
    table.appendChild(body);
    host.appendChild(table);
  }

  function reasonList(title, rows) {
    if (!rows.length) return null;
    const wrap = el('div', {});
    wrap.appendChild(el('h4', {}, title));
    wrap.appendChild(bullets(rows.map((r) => `${r.reason}: ${r.count.toLocaleString()}`)));
    return wrap;
  }

  function renderRejected(data) {
    const host = $('scanner-rejected');
    clear(host);
    const r = data.rejected;
    const spreadsRejected = r ? r.spread_reasons.reduce((sum, row) => sum + row.count, 0) : 0;
    setSummary('scanner-rejected-card', 'Why trades were rejected', spreadsRejected ? `${spreadsRejected.toLocaleString()} spreads` : '');
    if (!r) return emptyNote(host, 'Run a scan first.');
    host.appendChild(el('p', { class: 'hint' }, 'Each spread is counted once, under the first hard filter it failed. Ranking and risk limits never appear here: they only reorder or warn.'));
    [
      reasonList('Spreads that failed your filters', r.spread_reasons),
      reasonList('Spreads with unusable quotes', r.quote_reasons),
      reasonList('Companies and ETFs not scanned', r.stock_reasons),
    ].filter(Boolean).forEach((node) => host.appendChild(node));
    if (r.spread_examples.length) {
      host.appendChild(el('h4', {}, 'Examples'));
      host.appendChild(bullets(r.spread_examples.map((e) => `${e.ticker} ${e.strategy_label.toLowerCase()} ${e.short_strike}/${e.long_strike}, ${shortDay(e.expiry)}: ${e.reason}`)));
    }
    if (r.stock_examples.length) {
      host.appendChild(el('h4', {}, 'Tickers not scanned, examples'));
      host.appendChild(bullets(r.stock_examples.map((e) => `${e.ticker}: ${e.reason}`)));
    }
  }

  function renderRisk(data) {
    const host = $('scanner-risk');
    clear(host);
    const exposure = data.exposure;
    const risk = riskSummary(exposure);
    setSummary('scanner-risk-card', 'Your risk exposure', risk && risk.warn ? 'over a limit' : '');
    if (!exposure) return emptyNote(host, 'Not available.');
    const usage = (row) => `${usdWhole(row.used)}${row.limit === null ? '' : ` of ${usdWhole(row.limit)} limit${row.over ? ', OVER LIMIT' : ''}`}`;
    const rows = [
      ['Account value', exposure.account_value === null ? 'Not known' : usdWhole(exposure.account_value), exposure.account_source],
      ['Max loss, all open spreads', usage(exposure.total), null, 'neg'],
      ...exposure.tickers.map((row) => [`In ${row.name}`, usage(row)]),
      ...exposure.sectors.map((row) => [`In ${row.name}`, usage(row)]),
    ];
    host.appendChild(detailSection('Open credit spreads, by max loss', factsList(rows)));
  }

  function renderMarket(data) {
    const host = $('scanner-market');
    clear(host);
    if (!data.market) return emptyNote(host, 'Run a scan first.');
    host.appendChild(detailSection('Market right now', factsList([
      ['SPY', data.market.spy],
      ['QQQ', data.market.qqq],
      ['VIX', data.market.vix],
      ['Sectors in an uptrend', data.market.sectors_up.join(', ') || 'None'],
      ['Sectors in a downtrend', data.market.sectors_down.join(', ') || 'None'],
    ]), el('p', { class: 'hint' }, data.market.iv_rank_note)));
  }

  function renderTrack(data) {
    const host = $('scanner-track');
    clear(host);
    const track = data.track_record;
    if (!track) return emptyNote(host, 'Not available.');
    host.appendChild(detailSection('Recommendations and results', factsList([
      ['Trades recommended', track.recommended],
      ['Later traded', track.traded],
      ['Closed with a known result', track.closed],
      ['Actual win rate', pct(track.actual_win_rate_pct)],
      ['Average estimated chance of profit', pct(track.avg_estimated_pop_pct)],
    ]), el('p', { class: 'hint' }, track.note)));
  }

  function renderHow(data) {
    const host = $('scanner-how');
    clear(host);
    const how = el('ul', { class: 'hint-list' });
    for (const c of data.score_categories) {
      const li = el('li');
      li.appendChild(el('strong', {}, `${c.label} (${c.weight})`));
      li.appendChild(document.createTextNode(`: ${c.how}`));
      how.appendChild(li);
    }
    const ratings = data.ratings.map((r) => `${r.rating} from ${r.min_score}`).join(', ');
    host.appendChild(wide(detailSection('Three separate steps', bullets([
      'Hard filters decide whether a spread qualifies at all. Failing one rejects it.',
      'The list is ordered by rating, then by whether the expiration is inside your preferred DTE range, then by score: the seven parts below, less penalties for earnings, thin markets and what you already hold.',
      'Rating caps hold a trade at Good or Watch for a problem the score could hide, such as old quotes or earnings inside the trade. They never change the trade\'s numbers. The list sorts by rating first, so a trade held at Watch never sits above a Good one, whatever its score.',
    ]))));
    host.appendChild(wide(detailSection('Score, out of 100', how, el('p', { class: 'hint' },
      `${ratings}; below that is rejected. The score ranks trades by fixed rules; it has not been shown to predict results.`
    ))));
  }

  function renderCoverage(data) {
    const host = $('scanner-coverage');
    clear(host);
    const s = data.scan;
    if (!s.last_scan_at) return emptyNote(host, 'Run a scan first.');
    const counts = [
      ['Tickers looked at', s.universe_size],
      ['Passed the stock screen', s.stocks_passed],
      ['Stocks and ETFs scanned', s.underlyings_scanned],
      ['Option chains read', s.chains_fetched],
      ['Spreads checked', data.evaluated],
      ['Qualified', data.qualified],
    ].map(([name, value]) => [name, value === undefined || value === null ? null : value.toLocaleString()]);
    host.appendChild(detailSection('This scan', factsList(counts), el('p', { class: 'hint' }, `Data: ${s.data_source}. ${s.verify_note || ''}`)));
    if (data.universe_sources) {
      host.appendChild(detailSection('Where the companies come from', bullets(
        data.universe_sources.map((src) => `${src.label}: ${src.count.toLocaleString()}${src.note ? `. ${src.note}` : ''}`)
      )));
    }
  }

  /* ------------------------------------------------------------ page */

  function renderScanner() {
    const data = scan.data;
    if (!data) return;
    renderFilters(data);
    renderStatus(data);
    renderSummary(data);
    renderTop(data);
    renderAlso(data);
    renderRejected(data);
    renderRisk(data);
    renderMarket(data);
    renderTrack(data);
    renderHow(data);
    renderCoverage(data);
    if (typeof applySearchFilter === 'function') applySearchFilter();
  }

  function initScannerControls() {
    $('scanner-run').addEventListener('click', () => startScan('full'));
    $('scanner-refresh').addEventListener('click', () => startScan('refresh'));
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initScannerControls);
  else initScannerControls();

  global.loadSpreadScanner = loadSpreadScanner;
  global.renderSpreadScanner = renderScanner;
  global.sanitizeScannerSettings = sanitizeScannerSettings;
})(window);
