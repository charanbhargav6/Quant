/* Backtest tab. Two-view architecture (Hub <-> Dedicated Report Page) to eliminate congestion.
 * Mount: BacktestPage.mount(document.getElementById('bt-root')) */
(function (global) {
  'use strict';
  const PH = [['data', 'Data'], ['backtest', 'Backtest'], ['monte_carlo', 'Monte Carlo'], ['wfo', 'Walk-forward'], ['sensitivity', 'Sensitivity']];
  const REPORT_TABS = [
    ['overview', 'Overview & Equity'],
    ['is_oos', 'IS / OOS & Holdout'],
    ['monte_carlo', 'Monte Carlo'],
    ['wfo', 'Walk-Forward'],
    ['sensitivity', 'Sensitivity & Rigor'],
    ['logs', 'Logs & Config'],
  ];
  const TERMINAL = ['completed', 'negative', 'inconclusive', 'failed', 'cancelled'];
  const st = {
    root: null, caps: null, mt5: null, accounts: [], jobs: [], job: null, report: null, reportId: null,
    view: 'hub', // 'hub' | 'detail'
    tab: 'overview',
    eqUnit: 'usd', // 'usd' | 'r'
    charts: {},
    pendingChartJob: null,
    launcherOpen: true,
    multiMode: false,
    filterStatus: 'all',
    sortBy: 'date_desc',
    search: '',
    mcCfg: { sims: 2000, riskPct: 1.0, ruinPct: 10.0, mode: 'block', spaghetti: false },
    mcCustom: null,
    mcJobId: null,
    es: null, poll: null, hist: null, err: null, raf: 0, mounted: false,
  };

  const esc = s => (global.escHtml ? global.escHtml(s) : String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])));
  const base = () => (typeof global.apiBase === 'function' ? global.apiBase() : ((global.CRAVE_API_BASE || '').replace(/\/$/, '') || (location.protocol.startsWith('http') ? '' : 'http://127.0.0.1:8765')));
  async function api(path, opt = {}) {
    const h = { 'Content-Type': 'application/json' };
    if (global.CRAVE_API_TOKEN) h['X-CRAVE-Token'] = global.CRAVE_API_TOKEN;
    const fetcher = global.apiFetchWithCsrf || fetch;
    const method = (opt.method || 'GET').toUpperCase();
    const fetchOpt = { ...opt, headers: h };
    if (method === 'GET' && !('cache' in fetchOpt)) fetchOpt.cache = 'no-store';
    const r = await fetcher(base() + path, fetchOpt);
    let j = null; try { j = await r.json(); } catch (e) { }
    if (!r.ok) throw new Error((j && j.error) || ('HTTP ' + r.status));
    return j;
  }

  const num = (v, d = 2) => (v == null || isNaN(v)) ? '–' : Number(v).toFixed(d);
  const sgn = (v, d = 2, suf = '') => (v == null || isNaN(v)) ? '–' : `<span class="${v > 0 ? 'pos' : v < 0 ? 'neg' : ''}">${v > 0 ? '+' : ''}${Number(v).toFixed(d)}${suf}</span>`;
  const when = iso => { if (!iso) return '–'; const d = new Date(iso); return isNaN(d) ? esc(iso) : d.toLocaleString([], { month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit' }); };
  const pill = (s, txt) => `<span class="bt-pill ${esc((s || 'pending').toLowerCase())}">${esc(txt || s || 'pending')}</span>`;
  const isRunning = j => j && (j.status === 'running' || j.status === 'queued');

  function classifyJobFilter(j) {
    const status = String(j.status || '').toLowerCase();
    const verdict = String(j.verdict || '').toUpperCase();
    if (status === 'running' || status === 'queued') return 'running';
    if (status === 'cancelled' || verdict === 'CANCELLED') return 'cancelled';
    if (status === 'inconclusive' || verdict.includes('INCONCLUSIVE')) return 'skipped';
    if (verdict === 'ROBUST' || (status === 'completed' && !verdict.startsWith('FAILED') && verdict !== 'NEGATIVE')) return 'succeeded';
    return 'failed';
  }

  function filteredSortedJobs() {
    const q = (st.search || '').trim().toLowerCase();
    let list = (st.jobs || []).filter(j => {
      if (st.filterStatus !== 'all' && classifyJobFilter(j) !== st.filterStatus) return false;
      if (q) {
        const hay = `${j.strategy_name || ''} ${j.strategy_ref || ''} ${j.symbol || ''} ${j.verdict || ''}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
    const sumNum = (j, k, def) => {
      const v = (j.summary || {})[k];
      return (v == null || isNaN(v)) ? def : Number(v);
    };
    list = [...list].sort((a, b) => {
      switch (st.sortBy) {
        case 'date_asc':   return String(a.created_at || '').localeCompare(String(b.created_at || ''));
        case 'ret_desc':   return sumNum(b, 'return_pct', -1e9) - sumNum(a, 'return_pct', -1e9);
        case 'dd_asc':     return sumNum(a, 'max_dd_pct', 1e9) - sumNum(b, 'max_dd_pct', 1e9);
        case 'pf_desc':    return sumNum(b, 'profit_factor', -1e9) - sumNum(a, 'profit_factor', -1e9);
        case 'trades_desc':return sumNum(b, 'trades', -1) - sumNum(a, 'trades', -1);
        case 'date_desc':
        default:           return String(b.created_at || '').localeCompare(String(a.created_at || ''));
      }
    });
    return list;
  }

  /* ---------- MT5 helper ---------- */
  function _isoToday() { return new Date().toISOString().slice(0, 10); }
  function _isoOffset(days) { const d = new Date(); d.setDate(d.getDate() - days); return d.toISOString().slice(0, 10); }
  function fillMt5Eas(termPath) {
    const eaSel = st.root && st.root.querySelector('#bt-mt5-ea');
    if (!eaSel) return;
    const terms = (st.mt5 && st.mt5.terminals) || [];
    const chosen = terms.find(t => t.path === termPath) || terms.find(t => t.default) || terms[0];
    const eas = chosen ? (chosen.eas || []) : [];
    const custom = eas.filter(e => e.custom);
    const builtin = eas.filter(e => !e.custom);
    let html = '';
    if (custom.length) html += `<optgroup label="Custom EAs">${custom.map(e => `<option value="${esc(e.name)}" ${e.name.toLowerCase() === 'cravereplayea' ? 'selected' : ''}>${esc(e.label || e.name)}${e.name.toLowerCase() === 'cravereplayea' ? ' (CRAVE Replay)' : ''}</option>`).join('')}</optgroup>`;
    if (builtin.length) html += `<optgroup label="Built-in Advisors">${builtin.map(e => `<option value="${esc(e.name)}">${esc(e.label || e.name)}</option>`).join('')}</optgroup>`;
    if (!html) html = `<option value="CraveReplayEA">CraveReplayEA (CRAVE Replay)</option>`;
    eaSel.innerHTML = html;
    const replayOpt = Array.from(eaSel.options).find(o => o.value.toLowerCase() === 'cravereplayea');
    if (replayOpt) eaSel.value = replayOpt.value;
  }
  function applyMt5Status(r) {
    st.mt5 = r || null;
    if (!st.root) return;
    const badge = st.root.querySelector('#bt-mt5-status-badge');
    const termSel = st.root.querySelector('#bt-mt5-terminal');
    if (!r || !r.terminals || !r.terminals.length) {
      if (badge) { badge.className = 'bt-mt5-badge warn'; badge.textContent = 'No MT5 terminal found'; }
      if (termSel) termSel.innerHTML = '<option value="">Not detected</option>';
      fillMt5Eas('');
      return;
    }
    const defTerm = r.terminals.find(t => t.path === r.path) || r.terminals[0];
    const runningCount = r.terminals.filter(t => t.running).length;
    if (badge) {
      badge.className = 'bt-mt5-badge ' + (runningCount ? 'ok' : '');
      badge.textContent = defTerm.name + (defTerm.running ? ' ● Running' : ' ○ Idle');
    }
    if (termSel) {
      termSel.innerHTML = r.terminals.map(t =>
        `<option value="${esc(t.path)}" ${t.path === defTerm.path ? 'selected' : ''}>${esc(t.name)} ${t.running ? '● Running' : '○ Idle'} (${(t.eas || []).length} EAs)</option>`
      ).join('');
    }
    fillMt5Eas(defTerm.path);
  }

  /* ---------- Shell (Hub + Detail container) ---------- */
  function shell() {
    st.root.innerHTML = `<div class="bt-root">
      <div id="bt-banner"></div>
      <div id="bt-hub-wrap">
        <div class="panel bt-launch-panel">
          <div class="panel-header bt-launch-head" id="bt-launch-toggle" style="cursor:pointer">
            <div>
              <div class="panel-title">Run a Backtest</div>
              <div class="panel-subtitle">Causal MT5 simulation → Monte Carlo → Walk-Forward → Sensitivity &amp; DSR/PBO</div>
            </div>
            <button type="button" class="bt-btn ghost sm" id="bt-launch-collapse-btn">${st.launcherOpen ? 'Collapse ▴' : 'Expand ▾'}</button>
          </div>
          <div class="panel-body" id="bt-launch-body" style="${st.launcherOpen ? '' : 'display:none'}">
            <div class="bt-launch-stack">
              <div class="bt-mode-switch-bar">
                <div class="bt-mode-pills">
                  <button type="button" class="bt-mode-pill ${!st.multiMode ? 'active' : ''}" id="bt-mode-single">Single Strategy</button>
                  <button type="button" class="bt-mode-pill ${st.multiMode ? 'active' : ''}" id="bt-mode-multi">Multi-Strategy Account</button>
                </div>
                <span class="bt-note">Switch between single-strategy validation or multiple strategies sharing one account</span>
              </div>
              <div class="bt-core-grid">
                <div class="bt-field" id="bt-strat-wrap" style="${st.multiMode ? 'opacity:0.45' : ''}">
                  <label for="bt-strat">Strategy</label>
                  <select id="bt-strat" ${st.multiMode ? 'disabled' : ''}></select>
                </div>
                <div class="bt-field"><label for="bt-sym">Symbol</label><select id="bt-sym"></select></div>
                <div class="bt-field"><label for="bt-tf">Timeframe</label><select id="bt-tf">
                  <option value="auto">auto (per strategy)</option>
                  <option value="1m">1 min</option>
                  <option value="5m">5 min</option>
                  <option value="15m" selected>15 min (default)</option>
                  <option value="30m">30 min</option>
                  <option value="1h">1 hour</option>
                  <option value="4h">4 hour</option>
                  <option value="1d">1 day</option>
                  <option value="1w">1 week</option>
                </select></div>
                <div class="bt-field"><label for="bt-from">From</label><input id="bt-from" type="date" value="${_isoOffset(180)}" max="${_isoToday()}"></div>
                <div class="bt-field"><label for="bt-to">To</label><input id="bt-to" type="date" value="${_isoToday()}" max="${_isoToday()}"></div>
                <div class="bt-field"><label for="bt-mode">Data Mode</label><select id="bt-mode"><option value="ticks">Tick Data (real ticks)</option><option value="m1">OHLC M1 bars (fast)</option></select></div>
              </div>
              <div id="bt-multi-box" class="bt-card" style="display:none;margin-top:4px">
                <div class="bt-card-head">
                  <span class="bt-card-title">Multi-Strategy Shared Account Portfolio</span>
                  <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
                    <select id="bt-load-acct" class="bt-ctrl" style="max-width:210px"><option value="">Load from Account…</option></select>
                    <button type="button" class="bt-btn ghost sm" id="bt-load-acct-btn">Apply Account</button>
                  </div>
                </div>
                <div id="bt-multi-list" style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:10px"></div>
                <div class="bt-card-grid-2" style="grid-template-columns:repeat(3,1fr)">
                  <div class="bt-field"><label for="bt-max-open">Max Concurrent Positions</label><input id="bt-max-open" type="number" value="5" min="1" max="30"></div>
                  <div class="bt-field"><label for="bt-max-heat">Max Portfolio Heat (R)</label><input id="bt-max-heat" type="number" value="4.0" min="1" max="20" step="0.5"></div>
                  <div class="bt-field"><label for="bt-max-corr">Max Strategy/Asset Corr</label><input id="bt-max-corr" type="number" value="0.85" min="0.1" max="1.0" step="0.05"></div>
                </div>
              </div>
              <div class="bt-config-cards">
                <div class="bt-card">
                  <div class="bt-card-head"><span class="bt-card-title">Account &amp; Execution Costs</span><span class="bt-note">Asset-class friction</span></div>
                  <div class="bt-card-grid-2">
                    <div class="bt-field"><label for="bt-deposit">Deposit ($)</label><input id="bt-deposit" type="number" value="10000" min="100" max="10000000" step="100"></div>
                    <div class="bt-field"><label for="bt-leverage">Leverage</label><select id="bt-leverage">
                      <option value="1">1:1</option><option value="10">1:10</option><option value="20">1:20</option>
                      <option value="50">1:50</option><option value="100" selected>1:100</option>
                      <option value="200">1:200</option><option value="500">1:500</option>
                    </select></div>
                    <div class="bt-field"><label for="bt-friction">Friction Profile</label><select id="bt-friction">
                      <option value="ecn" selected>ECN Realistic (Comm + Swap)</option>
                      <option value="conservative">Conservative Stress</option>
                      <option value="zero">Zero (Raw Spread Only)</option>
                    </select></div>
                    <div class="bt-field"><label for="bt-sizing">Account Sizing</label><select id="bt-sizing">
                      <option value="additive_r" selected>Fixed 1% Risk (Fair R Parity)</option>
                      <option value="compounding">Compounding Equity (MT5 Risk %)</option>
                    </select></div>
                    <div class="bt-field"><label for="bt-risk-pct">Risk Per Trade (%)</label><input id="bt-risk-pct" type="number" value="1.0" min="0.1" max="25" step="0.25"></div>
                    <div class="bt-field"><label for="bt-engine-mode">Execution Engine</label><select id="bt-engine-mode">
                      <option value="crave" selected>CRAVE Simulator (WFO + Sensitivity + DSR)</option>
                      <option value="mt5_native">MT5 Native Tester (Exact .ex5 + .set)</option>
                    </select></div>
                    <div class="bt-field"><label for="bt-symbols-basket">Portfolio Basket (optional)</label><input id="bt-symbols-basket" type="text" placeholder="e.g. EURUSD=X,XAUUSD=X"></div>
                    <div class="bt-field"><label for="bt-commission">Commission Override ($/lot)</label><input id="bt-commission" type="number" value="" placeholder="Auto from profile" min="0" max="100" step="0.5"></div>
                    <div class="bt-field"><label for="bt-slippage">Slippage Override (% spread)</label><input id="bt-slippage" type="number" value="" placeholder="Auto from profile" min="0" max="200" step="5"></div>
                  </div>
                </div>
                <div class="bt-card">
                  <div class="bt-card-head"><span class="bt-card-title">Validation Split &amp; MT5 Terminal</span></div>
                  <div class="bt-field">
                    <div class="bt-split-head">
                      <label for="bt-is-pct">Chronological IS / OOS Split</label>
                      <div class="bt-split-badges">
                        <span class="bt-split-pill-is"><span id="bt-is-pct-label">70%</span> IS</span>
                        <span class="bt-split-pill-oos"><span id="bt-oos-pct-label">30%</span> OOS</span>
                      </div>
                    </div>
                    <div class="bt-split-track"><div class="bt-split-fill" id="bt-split-is-bar" style="width:70%"></div></div>
                    <input id="bt-is-pct" class="bt-range" type="range" min="10" max="90" value="70" step="5">
                  </div>
                  <div style="display:flex;flex-direction:column;gap:4px;margin-top:4px">
                    <label class="bt-check-inline"><input id="bt-holdout-isolate" type="checkbox" checked> Strict Holdout Lock (uncheck to preview full IS+OOS chart in one pass)</label>
                    <label class="bt-check-inline"><input id="bt-wfo-plateau" type="checkbox"> Plateau-Weighted WFO (anti-spike neighbor smoothing)</label>
                    <label class="bt-check-inline"><input id="bt-price-path" type="checkbox" checked> Price-Path Null Benchmark (block-resampled worlds)</label>
                  </div>
                  <div class="bt-mt5-box">
                    <div class="bt-mt5-toggle">
                      <label class="bt-mt5-toggle-lbl"><input id="bt-mt5" type="checkbox"> Launch MT5 Strategy Tester</label>
                      <span id="bt-mt5-status-badge" class="bt-mt5-badge">Checking…</span>
                    </div>
                    <div id="bt-mt5-ea-row" class="bt-mt5-panel" style="display:none">
                      <div class="bt-card-grid-2">
                        <div class="bt-field"><label for="bt-mt5-terminal">MT5 Terminal</label><select id="bt-mt5-terminal"><option value="">Loading…</option></select></div>
                        <div class="bt-field"><label for="bt-mt5-ea">Expert Advisor (.ex5)</label><select id="bt-mt5-ea"><option value="">Loading…</option></select></div>
                      </div>
                      <label class="bt-check-inline"><input id="bt-mt5-relaunch" type="checkbox" checked> Relaunch MT5 if already running</label>
                    </div>
                  </div>
                </div>
              </div>
              <div class="bt-action-bar">
                <div class="bt-hint" id="bt-hint"></div>
                <button class="bt-btn" id="bt-run">Run Backtest</button>
              </div>
            </div>
          </div>
        </div>

        <div id="bt-running-banner"></div>

        <div class="panel">
          <div class="panel-header bt-hist-header">
            <div>
              <div class="panel-title">Backtest Runs</div>
              <div class="panel-subtitle" id="bt-hist-count">Click any run to open its full report page</div>
            </div>
            <div class="bt-toolbar">
              <input id="bt-search" class="bt-ctrl" type="search" placeholder="Filter strategy or symbol…" value="${esc(st.search)}">
              <select id="bt-filter-status" class="bt-ctrl" title="Filter by outcome">
                <option value="all">Status: All</option>
                <option value="succeeded">Succeeded (Robust)</option>
                <option value="failed">Failed / Negative</option>
                <option value="skipped">Skipped / Inconclusive</option>
                <option value="running">Running / Queued</option>
                <option value="cancelled">Cancelled</option>
              </select>
              <select id="bt-sort" class="bt-ctrl" title="Sort runs">
                <option value="date_desc">Sort: Date (Newest)</option>
                <option value="date_asc">Sort: Date (Oldest)</option>
                <option value="ret_desc">Sort: Return % ↓</option>
                <option value="dd_asc">Sort: Max DD % ↑</option>
                <option value="pf_desc">Sort: Profit Factor ↓</option>
                <option value="trades_desc">Sort: Trades ↓</option>
              </select>
            </div>
          </div>
          <div class="panel-body-flush bt-scroll" id="bt-history"></div>
        </div>
      </div>

      <div id="bt-detail-wrap" style="display:none"></div>
    </div>`;

    st.root.querySelector('#bt-launch-toggle').onclick = e => {
      if (e.target.closest('input,select,label')) return;
      st.launcherOpen = !st.launcherOpen;
      st.root.querySelector('#bt-launch-body').style.display = st.launcherOpen ? '' : 'none';
      st.root.querySelector('#bt-launch-collapse-btn').textContent = st.launcherOpen ? 'Collapse ▴' : 'Expand ▾';
    };
    st.root.querySelector('#bt-run').onclick = run;
    const isSlider = st.root.querySelector('#bt-is-pct');
    isSlider.oninput = () => {
      const v = parseInt(isSlider.value);
      st.root.querySelector('#bt-is-pct-label').textContent = v + '%';
      st.root.querySelector('#bt-oos-pct-label').textContent = (100 - v) + '%';
      const bar = st.root.querySelector('#bt-split-is-bar');
      if (bar) bar.style.width = v + '%';
    };
    const mt5Chk = st.root.querySelector('#bt-mt5');
    mt5Chk.onchange = () => {
      st.root.querySelector('#bt-mt5-ea-row').style.display = mt5Chk.checked ? '' : 'none';
      if (mt5Chk.checked && !st.mt5) api('/api/backtests/mt5_status').then(applyMt5Status).catch(() => {});
    };
    st.root.querySelector('#bt-mt5-terminal').onchange = e => fillMt5Eas(e.target.value);
    function syncPresetDefaults(updateTf = true) {
      const s = (st.caps && st.caps.strategies || []).find(x => x.ref === st.root.querySelector('#bt-strat').value);
      const sym = (st.root.querySelector('#bt-sym')?.value || s?.symbol || '').trim();
      const tfSel = st.root.querySelector('#bt-tf');
      const presetTf = (s && s.symbol_timeframes && sym && s.symbol_timeframes[sym]) || (s && s.timeframe) || '';
      if (updateTf && tfSel && presetTf && Array.from(tfSel.options).some(o => o.value === presetTf)) {
        tfSel.value = presetTf;
      }
      const sizingEl = st.root.querySelector('#bt-sizing');
      const riskEl = st.root.querySelector('#bt-risk-pct');
      const presetRisk = (s && s.symbol_risk_pct && sym && s.symbol_risk_pct[sym] != null) ? Number(s.symbol_risk_pct[sym]) : null;
      if (riskEl) {
        if (sizingEl && sizingEl.value === 'compounding' && presetRisk != null && presetRisk > 0) {
          riskEl.value = String(presetRisk);
        } else if (sizingEl && sizingEl.value === 'additive_r' && (riskEl.value === '' || Number(riskEl.value) === presetRisk)) {
          riskEl.value = '1.0';
        }
      }
    }
    st.root.querySelector('#bt-strat').onchange = e => {
      const s = (st.caps && st.caps.strategies || []).find(x => x.ref === e.target.value);
      if (s && s.symbol) {
        const symSel = st.root.querySelector('#bt-sym');
        const allSyms = (st.caps && st.caps.all_symbols) || [];
        symSel.value = allSyms.includes(s.symbol) ? s.symbol : '';
      }
      syncPresetDefaults(true);
      hint();
    };
    function setMultiMode(on) {
      st.multiMode = !!on;
      const b1 = st.root.querySelector('#bt-mode-single');
      const b2 = st.root.querySelector('#bt-mode-multi');
      if (b1) b1.classList.toggle('active', !st.multiMode);
      if (b2) b2.classList.toggle('active', st.multiMode);
      const box = st.root.querySelector('#bt-multi-box');
      if (box) box.style.display = st.multiMode ? '' : 'none';
      const sel = st.root.querySelector('#bt-strat');
      const wrap = st.root.querySelector('#bt-strat-wrap');
      if (sel) sel.disabled = st.multiMode;
      if (wrap) wrap.style.opacity = st.multiMode ? '0.45' : '1';
      const tfSel = st.root.querySelector('#bt-tf');
      if (st.multiMode && tfSel) tfSel.value = 'auto';
      hint();
    }
    const bSingle = st.root.querySelector('#bt-mode-single');
    const bMulti = st.root.querySelector('#bt-mode-multi');
    if (bSingle) bSingle.onclick = () => setMultiMode(false);
    if (bMulti) bMulti.onclick = () => setMultiMode(true);
    const acctBtn = st.root.querySelector('#bt-load-acct-btn');
    if (acctBtn) {
      acctBtn.onclick = () => {
        const aid = st.root.querySelector('#bt-load-acct')?.value;
        const acc = (st.accounts || []).find(a => String(a.id) === String(aid));
        if (!acc) return;
        const enabled = Array.isArray(acc.strategies_enabled) ? acc.strategies_enabled : ['all'];
        const useAll = enabled.includes('all');
        st.root.querySelectorAll('#bt-multi-list input[type="checkbox"]').forEach(cb => {
          const id = cb.dataset.id || cb.value;
          cb.checked = useAll || enabled.includes(id);
        });
        if (acc.balance > 0) st.root.querySelector('#bt-deposit').value = Math.round(acc.balance);
        hint();
      };
    }
    st.root.querySelector('#bt-tf').onchange = () => hint();
    st.root.querySelector('#bt-sym').onchange = () => { syncPresetDefaults(!st.multiMode); hint(); };
    if (st.root.querySelector('#bt-sizing')) st.root.querySelector('#bt-sizing').onchange = () => { syncPresetDefaults(false); hint(); };
    if (st.root.querySelector('#bt-engine-mode')) st.root.querySelector('#bt-engine-mode').onchange = () => hint();
    st.root.querySelector('#bt-from').onchange = () => hint();
    st.root.querySelector('#bt-to').onchange = () => hint();
    st.root.querySelector('#bt-filter-status').onchange = e => { st.filterStatus = e.target.value; renderHistoryOnly(); };
    st.root.querySelector('#bt-sort').onchange = e => { st.sortBy = e.target.value; renderHistoryOnly(); };
    st.root.querySelector('#bt-search').oninput = e => { st.search = e.target.value; renderHistoryOnly(); };
    if (global.CraveSelect && typeof global.CraveSelect.enhanceAll === 'function') {
      global.CraveSelect.enhanceAll(st.root);
    }
  }

  function hint() {
    const s = (st.caps && st.caps.strategies || []).find(x => x.ref === st.root.querySelector('#bt-strat').value);
    const el = st.root.querySelector('#bt-hint'); if (!el) return;
    if (!st.caps || !(st.caps.strategies || []).some(x => x.backtestable)) {
      el.innerHTML = '<span class="bt-note">No active backtestable strategies yet. Upload a Python Strategy in <b>Strategies → Add Strategy</b>.</span>';
      return;
    }
    const sym = (st.root.querySelector('#bt-sym').value || (s && s.symbol) || '').trim();
    const c = (st.caps.cache || []).find(x => s && x.symbol === sym);
    const expectedTf = (s && s.symbol_timeframes && sym && s.symbol_timeframes[sym]) || (s && s.timeframe) || '';
    const tfVal = st.root.querySelector('#bt-tf') ? st.root.querySelector('#bt-tf').value : '';
    const tfWarn = (expectedTf && tfVal && tfVal !== 'auto' && tfVal !== expectedTf)
      ? `<span class="bt-bad">⚠ Preset/strategy declares <b>${esc(expectedTf)}</b> for ${esc(sym || 'asset')} (currently selected ${esc(tfVal)}).</span> `
      : '';
    const presetRisk = (s && s.symbol_risk_pct && sym && s.symbol_risk_pct[sym] != null) ? Number(s.symbol_risk_pct[sym]) : null;
    const presetBadge = (s && s.symbol_timeframes && sym && s.symbol_timeframes[sym])
      ? `<span class="bt-note">Preset: <b>${esc(s.symbol_timeframes[sym])}</b>${presetRisk != null ? ` · .set risk <b>${presetRisk}%</b>` : ''}.</span> `
      : '';
    const engMode = st.root.querySelector('#bt-engine-mode')?.value || 'crave';
    const engNote = (engMode === 'mt5_native' && s && !s.has_mql5 && !st.root.querySelector('#bt-mt5-ea')?.value)
      ? `<span class="bt-bad">⚠ MT5 Native requires an .mq5 source or choosing an .ex5 EA below.</span> `
      : '';
    el.innerHTML = engNote + tfWarn + presetBadge + (s && !s.backtestable ? `<span class="bt-bad">Not backtestable: ${esc(s.reason)}</span>` : '') +
      (c ? ` Cache: ${esc(c.days)} days (${esc(c.first)} → ${esc(c.last)}), volume = ${esc(c.volume_kind)}.` : ' Data will download from MT5 if not cached.');
  }

  function fillCaps() {
    const sel = st.root.querySelector('#bt-strat'); const g = { registry: [], custom: [] };
    const visible = (st.caps.strategies || []).filter(s => s.kind !== 'candidate' && s.enabled !== false && s.backtestable);
    visible.forEach(s => {
      if (s.kind === 'custom') g.custom.push(s);
      else g.registry.push(s);
    });
    const opt = s => `<option value="${esc(s.ref)}">${esc(s.name)}</option>`;
    sel.innerHTML = (g.registry.length ? `<optgroup label="Registered strategies">${g.registry.map(opt).join('')}</optgroup>` : '') +
      (g.custom.length ? `<optgroup label="Custom / Uploaded Python strategies">${g.custom.map(opt).join('')}</optgroup>` : '');
    const first = visible[0];
    const symSel = st.root.querySelector('#bt-sym');
    const allSyms = st.caps.all_symbols || ['EURUSD=X', 'GBPUSD=X', 'USDJPY=X', 'XAUUSD=X', 'BTC-USD'];
    const groups = { 'Forex': [], 'Gold / Silver': [], 'Crypto': [], 'Other': [] };
    allSyms.forEach(s => {
      if (/^(EUR|GBP|USD|AUD|NZD|CAD|CHF|JPY|NOK|SEK|DKK)/.test(s) && s.includes('=X')) groups['Forex'].push(s);
      else if (/XAU|XAG|GC=F|SI=F|GOLD|SILVER/.test(s)) groups['Gold / Silver'].push(s);
      else if (/BTC|ETH|SOL|XRP|ADA|USDT/.test(s)) groups['Crypto'].push(s);
      else groups['Other'].push(s);
    });
    symSel.innerHTML = `<option value="">auto (from strategy)</option>` +
      Object.entries(groups).filter(([, v]) => v.length).map(([label, syms]) =>
        `<optgroup label="${esc(label)}">${syms.map(s => `<option value="${esc(s)}">${esc(s)}</option>`).join('')}</optgroup>`
      ).join('');
    if (first) {
      sel.value = first.ref;
      const defSym = first.symbol || '';
      symSel.value = allSyms.includes(defSym) ? defSym : '';
      const tfSel = st.root.querySelector('#bt-tf');
      const initTf = (first.symbol_timeframes && symSel.value && first.symbol_timeframes[symSel.value]) || first.timeframe;
      if (tfSel && initTf && Array.from(tfSel.options).some(o => o.value === initTf)) {
        tfSel.value = initTf;
      }
    }
    const mList = st.root.querySelector('#bt-multi-list');
    if (mList) {
      mList.innerHTML = visible.map((s, idx) =>
        `<label class="bt-strat-chip">
          <input type="checkbox" value="${esc(s.ref)}" data-id="${esc(s.id || s.ref)}" ${idx < 2 ? 'checked' : ''}>
          <span><b>${esc(s.name)}</b> <small class="bt-note">(${esc(s.symbol || 'auto')} · ${esc(s.timeframe || '15m')})</small></span>
        </label>`
      ).join('') || '<span class="bt-note">No active backtestable strategies found.</span>';
    }
    hint();
  }

  function fillAccountsDropdown() {
    const sel = st.root && st.root.querySelector('#bt-load-acct');
    if (!sel) return;
    sel.innerHTML = `<option value="">Load from Account…</option>` + (st.accounts || []).map(a =>
      `<option value="${esc(a.id)}">${esc(a.name || a.id)} ($${num(a.balance, 0)})</option>`
    ).join('');
  }

  /* ---------- Charts & Tables ---------- */
  /* ---------- Interactive Chart.js Builders & Helpers ---------- */
  function destroyCharts() {
    Object.values(st.charts || {}).forEach(c => {
      try { if (c && typeof c.destroy === 'function') c.destroy(); } catch (_) { }
    });
    st.charts = {};
  }

  function themePalette() {
    const isLight = document.documentElement.getAttribute('data-theme') === 'light';
    return {
      isLight,
      text: isLight ? '#475569' : '#94a3b8',
      textStrong: isLight ? '#0f172a' : '#f1f5f9',
      grid: isLight ? 'rgba(15, 23, 42, 0.08)' : 'rgba(148, 163, 184, 0.12)',
      zeroLine: isLight ? 'rgba(100, 116, 139, 0.45)' : 'rgba(148, 163, 184, 0.35)',
      tooltipBg: isLight ? 'rgba(15, 23, 42, 0.96)' : 'rgba(7, 11, 20, 0.96)',
      tooltipBorder: isLight ? 'rgba(37, 99, 235, 0.45)' : 'rgba(96, 165, 250, 0.45)',
      netPos: isLight ? '#059669' : '#10b981',
      netNeg: isLight ? '#dc2626' : '#f87171',
      nocost: isLight ? '#d97706' : '#f59e0b',
      amber: isLight ? '#d97706' : '#f59e0b',
      cobalt: isLight ? '#2563eb' : '#3b82f6',
      oosTint: isLight ? 'rgba(217, 119, 6, 0.07)' : 'rgba(245, 158, 11, 0.075)',
      oosBorder: isLight ? '#d97706' : '#fbbf24',
      fanOuter: isLight ? 'rgba(37, 99, 235, 0.13)' : 'rgba(59, 130, 246, 0.16)',
      fanInner: isLight ? 'rgba(37, 99, 235, 0.27)' : 'rgba(59, 130, 246, 0.34)',
      spaghetti: isLight ? 'rgba(100, 116, 139, 0.16)' : 'rgba(148, 163, 184, 0.16)',
    };
  }

  function resolveEquityTimeline(j, rep) {
    const ph = (j && j.phases) || {};
    const det = (ph.backtest && ph.backtest.detail) || {};
    const live = (j && j.live) || {};
    const m = (ph.backtest && ph.backtest.metrics) || {};
    if (rep && rep.equity_timeline && Array.isArray(rep.equity_timeline.points) && rep.equity_timeline.points.length >= 2) {
      return rep.equity_timeline;
    }
    if (det.equity_timeline && Array.isArray(det.equity_timeline.points) && det.equity_timeline.points.length >= 2) {
      return det.equity_timeline;
    }
    const rawCurve = (rep && rep.equity_curve && rep.equity_curve.length >= 2) ? rep.equity_curve : (live.equity || m.equity);
    if (!Array.isArray(rawCurve) || rawCurve.length < 2) return null;
    const dep = Number((rep && rep.capital_and_leverage_suitability && rep.capital_and_leverage_suitability.tested_deposit_usd) || det.deposit || m.deposit || 10000);
    const risk = Number((((rep && rep.capital_and_leverage_suitability) || {}).risk_per_trade_pct) || 1.0) / 100.0;
    let cumGrossR = 0;
    let eqGrossUsd = dep;
    const pts = [{ idx: 0, t: '', t_short: 'Start', phase: 'IS', net_r: 0, nocost_r: 0, net_usd: dep, nocost_usd: dep }];
    rawCurve.forEach((p, idx) => {
      const nr = Array.isArray(p) ? Number(p[1] || 0) : Number(p.cum_r || 0);
      const trNetR = Array.isArray(p) ? 0 : Number(p.net_r || 0);
      const trGrossR = Array.isArray(p) ? trNetR : Number(p.gross_r != null ? p.gross_r : trNetR);
      cumGrossR += trGrossR;
      const nUsd = (!Array.isArray(p) && p.equity_usd != null) ? Number(p.equity_usd) : (dep + nr * risk * dep);
      if (!Array.isArray(p) && p.pnl_usd != null && Math.abs(trNetR) > 1e-6) {
        eqGrossUsd += Number(p.pnl_usd) * (trGrossR / trNetR);
      } else {
        eqGrossUsd = dep + cumGrossR * risk * dep;
      }
      pts.push({
        idx: idx + 1,
        t: (!Array.isArray(p) && p.exit_time) ? p.exit_time : ('#' + (idx + 1)),
        t_short: (!Array.isArray(p) && p.exit_time) ? String(p.exit_time).slice(0, 10) : ('#' + (idx + 1)),
        phase: 'IS',
        net_r: Math.round(nr * 1000) / 1000,
        nocost_r: Math.round((Array.isArray(p) ? nr : cumGrossR) * 1000) / 1000,
        net_usd: Math.round(nUsd * 100) / 100,
        nocost_usd: Math.round((Array.isArray(p) ? nUsd : eqGrossUsd) * 100) / 100,
      });
    });
    const last = pts[pts.length - 1];
    return {
      points: pts, has_dual: !Array.isArray(rawCurve[0]), has_oos: false,
      oos_source: 'none', split_idx: null, deposit: dep,
      final_net_usd: last.net_usd, final_nocost_usd: last.nocost_usd, cost_drag_usd: Math.round((last.nocost_usd - last.net_usd) * 100) / 100,
      final_net_r: last.net_r, final_nocost_r: last.nocost_r, cost_drag_r: Math.round((last.nocost_r - last.net_r) * 1000) / 1000,
    };
  }

  function buildEquityCardHTML(j, rep) {
    const tl = resolveEquityTimeline(j, rep);
    if (!tl || !tl.points || tl.points.length < 2) {
      return `<div class="bt-card" style="margin-top:14px"><div class="bt-card-head"><span class="bt-card-title">Equity Curve</span></div><div class="bt-note">Equity curve appears when at least 2 trades execute.</div></div>`;
    }
    const unit = st.eqUnit || 'usd';
    const isUsd = unit === 'usd';
    const netEnd = isUsd ? `$${Number(tl.final_net_usd || 0).toLocaleString(undefined, { maximumFractionDigits: 0 })}` : `${Number(tl.final_net_r || 0) >= 0 ? '+' : ''}${num(tl.final_net_r, 2)}R`;
    const ncEnd = isUsd ? `$${Number(tl.final_nocost_usd || 0).toLocaleString(undefined, { maximumFractionDigits: 0 })}` : `${Number(tl.final_nocost_r || 0) >= 0 ? '+' : ''}${num(tl.final_nocost_r, 2)}R`;
    const dragVal = isUsd ? Number(tl.cost_drag_usd || 0) : Number(tl.cost_drag_r || 0);
    const dragFmt = isUsd ? `-$${Math.abs(dragVal).toLocaleString(undefined, { maximumFractionDigits: 0 })}` : `-${num(Math.abs(dragVal), 2)}R`;
    const oosBadge = tl.has_oos
      ? `<span class="bt-pill pass">${tl.oos_source === 'holdout' ? 'IS + Holdout OOS' : 'Full IS + OOS'} (${esc(tl.is_trades || '')} / ${esc(tl.oos_trades || '')})</span>`
      : `<span class="bt-pill inconclusive">${tl.oos_source === 'holdout_untouched' ? 'In-Sample Only · Holdout Locked' : 'In-Sample Curve'}</span>`;
    return `<div class="bt-card bt-eq-card" style="margin-top:14px">
      <div class="bt-card-head" style="flex-wrap:wrap;gap:10px">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
          <span class="bt-card-title">Dual Equity Curve · With Costs vs Without Costs</span>
          ${oosBadge}
        </div>
        <div class="bt-eq-controls">
          <div class="bt-unit-pills" role="group" aria-label="Equity Curve Unit">
            <button type="button" class="bt-unit-pill ${isUsd ? 'active' : ''}" data-eq-unit="usd">$ Capital</button>
            <button type="button" class="bt-unit-pill ${!isUsd ? 'active' : ''}" data-eq-unit="r">R-Multiples</button>
          </div>
        </div>
      </div>
      <div class="bt-chart-kpis">
        <div class="bt-chart-kpi"><i class="dot net"></i><span>With Costs:</span> <b>${esc(netEnd)}</b></div>
        <div class="bt-chart-kpi"><i class="dot nocost"></i><span>Without Costs:</span> <b>${esc(ncEnd)}</b></div>
        <div class="bt-chart-kpi"><i class="dot drag"></i><span>Friction Drag:</span> <b class="${dragVal > 0 ? 'neg' : ''}">${esc(dragFmt)}</b></div>
      </div>
      <div class="bt-canvas-wrap" style="height:290px">
        <canvas id="bt-eq-canvas"></canvas>
      </div>
    </div>`;
  }

  function renderEquityChartJS(j, rep) {
    const canvas = st.root && st.root.querySelector('#bt-eq-canvas');
    if (!canvas || !global.Chart) return;
    const tl = resolveEquityTimeline(j, rep);
    if (!tl || !tl.points || tl.points.length < 2) return;
    const pal = themePalette();
    const isUsd = (st.eqUnit || 'usd') === 'usd';
    const pts = tl.points;
    const labels = pts.map((p, i) => i === 0 ? 'Start' : (p.t_short || ('#' + p.idx)));
    const netArr = pts.map(p => isUsd ? Number(p.net_usd) : Number(p.net_r));
    const ncArr = pts.map(p => isUsd ? Number(p.nocost_usd) : Number(p.nocost_r));
    const baseline = isUsd ? Number(tl.deposit || netArr[0] || 10000) : 0;
    const netColor = netArr[netArr.length - 1] >= baseline ? pal.netPos : pal.netNeg;
    const splitIdx = (tl.has_oos && tl.split_idx != null && tl.split_idx > 0 && tl.split_idx < pts.length) ? tl.split_idx : null;

    const ctx2d = canvas.getContext('2d');
    const grad = ctx2d.createLinearGradient(0, 0, 0, 270);
    grad.addColorStop(0, netArr[netArr.length - 1] >= baseline ? (pal.isLight ? 'rgba(5,150,105,0.22)' : 'rgba(16,185,129,0.25)') : (pal.isLight ? 'rgba(220,38,38,0.18)' : 'rgba(248,113,113,0.20)'));
    grad.addColorStop(1, 'rgba(0,0,0,0)');

    const isOosPlugin = {
      id: 'isOosDivider',
      beforeDraw(chart) {
        if (splitIdx == null) return;
        const { ctx, chartArea, scales: { x } } = chart;
        if (!chartArea || !x) return;
        const px = x.getPixelForValue(splitIdx);
        if (!isFinite(px)) return;
        ctx.save();
        ctx.fillStyle = pal.oosTint;
        ctx.fillRect(px, chartArea.top, Math.max(0, chartArea.right - px), chartArea.bottom - chartArea.top);
        ctx.strokeStyle = pal.oosBorder;
        ctx.lineWidth = 1.6;
        ctx.setLineDash([5, 4]);
        ctx.beginPath();
        ctx.moveTo(px, chartArea.top);
        ctx.lineTo(px, chartArea.bottom);
        ctx.stroke();
        ctx.setLineDash([]);
        const lbl = tl.oos_source === 'holdout' ? 'Holdout OOS →' : 'OOS →';
        ctx.font = '700 10.5px Inter, system-ui, sans-serif';
        ctx.fillStyle = pal.oosBorder;
        ctx.fillText(lbl, Math.min(chartArea.right - 84, px + 6), chartArea.top + 14);
        if (px - chartArea.left > 75) {
          ctx.fillStyle = pal.text;
          ctx.fillText('← In-Sample', Math.max(chartArea.left + 6, px - 74), chartArea.top + 14);
        }
        ctx.restore();
      },
      afterDatasetsDraw(chart) {
        const active = chart.tooltip && chart.tooltip._active;
        if (!active || !active.length) return;
        const { ctx, chartArea } = chart;
        const xPos = active[0].element.x;
        ctx.save();
        ctx.strokeStyle = pal.isLight ? 'rgba(15,23,42,0.22)' : 'rgba(226,232,240,0.25)';
        ctx.lineWidth = 1;
        ctx.setLineDash([3, 3]);
        ctx.beginPath();
        ctx.moveTo(xPos, chartArea.top);
        ctx.lineTo(xPos, chartArea.bottom);
        ctx.stroke();
        ctx.restore();
      }
    };

    st.charts.equity = new global.Chart(ctx2d, {
      type: 'line',
      data: {
        labels,
        datasets: [
          {
            label: 'With Costs (Net)',
            data: netArr,
            borderColor: netColor,
            backgroundColor: grad,
            borderWidth: 2.4,
            fill: true,
            pointRadius: 0,
            pointHoverRadius: 4,
            pointHoverBackgroundColor: netColor,
            tension: 0.14,
          },
          {
            label: 'Without Costs (Gross 0-Friction)',
            data: ncArr,
            borderColor: pal.nocost,
            borderWidth: 1.9,
            borderDash: [6, 4],
            fill: false,
            pointRadius: 0,
            pointHoverRadius: 4,
            pointHoverBackgroundColor: pal.nocost,
            tension: 0.14,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: {
          legend: { display: false },
          tooltip: {
            backgroundColor: pal.tooltipBg,
            borderColor: pal.tooltipBorder,
            borderWidth: 1,
            padding: 10,
            titleFont: { size: 11.5, weight: '700' },
            bodyFont: { family: "'JetBrains Mono', monospace", size: 11.5 },
            callbacks: {
              title(items) {
                const i = items[0] ? items[0].dataIndex : 0;
                const p = pts[i] || {};
                const phTag = p.phase ? ` [${p.phase}]` : '';
                return `#${p.idx || 0} · ${p.t || p.t_short || ''}${phTag}`;
              },
              label(item) {
                const i = item.dataIndex;
                const p = pts[i] || {};
                if (item.datasetIndex === 0) {
                  return isUsd
                    ? ` With Costs: $${Number(p.net_usd).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} (${p.net_r >= 0 ? '+' : ''}${Number(p.net_r).toFixed(2)}R)`
                    : ` With Costs: ${p.net_r >= 0 ? '+' : ''}${Number(p.net_r).toFixed(2)}R ($${Number(p.net_usd).toLocaleString()})`;
                }
                return isUsd
                  ? ` Without Costs: $${Number(p.nocost_usd).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} (${p.nocost_r >= 0 ? '+' : ''}${Number(p.nocost_r).toFixed(2)}R)`
                  : ` Without Costs: ${p.nocost_r >= 0 ? '+' : ''}${Number(p.nocost_r).toFixed(2)}R ($${Number(p.nocost_usd).toLocaleString()})`;
              },
              afterBody(items) {
                const i = items[0] ? items[0].dataIndex : 0;
                const p = pts[i] || {};
                const dUsd = Number(p.nocost_usd || 0) - Number(p.net_usd || 0);
                const dR = Number(p.nocost_r || 0) - Number(p.net_r || 0);
                return [` Cost Drag: -$${Math.abs(dUsd).toFixed(2)} (${dR >= 0 ? '-' : '+'}${Math.abs(dR).toFixed(2)}R)`];
              }
            }
          }
        },
        scales: {
          x: {
            ticks: { color: pal.text, maxTicksLimit: 9, font: { size: 10.5 } },
            grid: { display: false },
          },
          y: {
            ticks: {
              color: pal.text,
              font: { family: "'JetBrains Mono', monospace", size: 10.5 },
              callback: v => isUsd ? ('$' + Number(v).toLocaleString()) : ((v > 0 ? '+' : '') + Number(v).toFixed(1) + 'R'),
            },
            grid: { color: pal.grid },
          }
        }
      },
      plugins: [isOosPlugin],
    });
  }

  function renderMcChartsJS(fan, showSpaghetti, customMode, ddHist, ruinLimitPct) {
    const pal = themePalette();
    const fanCanvas = st.root && st.root.querySelector('#bt-mc-fan-canvas');
    const f = fan && (fan[customMode] || fan.block || fan.iid);
    if (fanCanvas && global.Chart && f && f.p50 && f.p50.length >= 2) {
      const labels = (fan.trade_idx && fan.trade_idx.length === f.p50.length)
        ? fan.trade_idx.map(t => 'T' + t)
        : f.p50.map((_, i) => 'T' + (i + 1));
      const datasets = [
        { label: 'p5 (Worst 5%)', data: f.p5, borderColor: 'rgba(59,130,246,0.28)', borderWidth: 1, pointRadius: 0, fill: false, tension: 0.18 },
        { label: 'p95 (Best 5%)', data: f.p95, borderColor: 'rgba(59,130,246,0.28)', borderWidth: 1, backgroundColor: pal.fanOuter, pointRadius: 0, fill: '-1', tension: 0.18 },
        { label: 'p25', data: f.p25, borderColor: 'rgba(59,130,246,0.45)', borderWidth: 1, pointRadius: 0, fill: false, tension: 0.18 },
        { label: 'p75', data: f.p75, borderColor: 'rgba(59,130,246,0.45)', borderWidth: 1, backgroundColor: pal.fanInner, pointRadius: 0, fill: '-1', tension: 0.18 },
        { label: 'Median (p50)', data: f.p50, borderColor: pal.amber, borderWidth: 2.6, pointRadius: 0, pointHoverRadius: 4, fill: false, tension: 0.18 },
      ];
      if (showSpaghetti && Array.isArray(fan.sample_paths)) {
        fan.sample_paths.slice(0, 60).forEach(sp => {
          datasets.push({
            label: '_sp',
            data: sp,
            borderColor: pal.spaghetti,
            borderWidth: 0.85,
            pointRadius: 0,
            fill: false,
            tension: 0.15,
          });
        });
      }
      st.charts.mcFan = new global.Chart(fanCanvas.getContext('2d'), {
        type: 'line',
        data: { labels, datasets },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          interaction: { mode: 'index', intersect: false },
          plugins: {
            legend: {
              display: true,
              labels: { color: pal.text, boxWidth: 12, font: { size: 11 }, filter: item => item.text !== '_sp' },
            },
            tooltip: {
              backgroundColor: pal.tooltipBg,
              borderColor: pal.tooltipBorder,
              borderWidth: 1,
              filter: item => item.dataset.label !== '_sp',
              callbacks: {
                label: item => ` ${item.dataset.label}: ${Number(item.raw) >= 0 ? '+' : ''}${Number(item.raw).toFixed(2)}R`,
              }
            }
          },
          scales: {
            x: { ticks: { color: pal.text, maxTicksLimit: 10, font: { size: 10 } }, grid: { display: false } },
            y: {
              ticks: { color: pal.text, font: { family: "'JetBrains Mono', monospace", size: 10.5 }, callback: v => (v > 0 ? '+' : '') + Number(v).toFixed(1) + 'R' },
              grid: { color: pal.grid },
            }
          }
        }
      });
    }

    const histCanvas = st.root && st.root.querySelector('#bt-mc-hist-canvas');
    if (histCanvas && global.Chart && ddHist && ddHist.edges_pct && ddHist.block_counts && ddHist.block_counts.length) {
      const cnt = ddHist.block_counts;
      const icnt = ddHist.iid_counts || [];
      const edges = ddHist.edges_pct;
      const labels = cnt.map((_, i) => `${Number(edges[i]).toFixed(1)}–${Number(edges[i + 1] != null ? edges[i + 1] : edges[i]).toFixed(1)}%`);
      const maxEdge = Number(edges[edges.length - 1] || 1);
      const minEdge = Number(edges[0] || 0);
      const ruinLinePlugin = {
        id: 'ruinLimitLine',
        afterDraw(chart) {
          if (ruinLimitPct == null || !isFinite(ruinLimitPct) || ruinLimitPct < minEdge || ruinLimitPct > maxEdge) return;
          const { ctx, chartArea } = chart;
          const frac = (ruinLimitPct - minEdge) / Math.max(1e-6, maxEdge - minEdge);
          const x = chartArea.left + frac * (chartArea.right - chartArea.left);
          ctx.save();
          ctx.strokeStyle = pal.netNeg;
          ctx.lineWidth = 1.8;
          ctx.setLineDash([5, 4]);
          ctx.beginPath();
          ctx.moveTo(x, chartArea.top);
          ctx.lineTo(x, chartArea.bottom);
          ctx.stroke();
          ctx.setLineDash([]);
          ctx.font = '700 10.5px Inter, system-ui, sans-serif';
          ctx.fillStyle = pal.netNeg;
          ctx.fillText(`Limit ${num(ruinLimitPct, 1)}%`, Math.min(chartArea.right - 72, x + 5), chartArea.top + 13);
          ctx.restore();
        }
      };
      const datasets = [];
      if (icnt.length) {
        datasets.push({ label: 'IID DD Count', data: icnt, backgroundColor: pal.isLight ? 'rgba(37,99,235,0.55)' : 'rgba(59,130,246,0.6)', borderRadius: 3 });
      }
      datasets.push({ label: 'Block-Clustered DD Count', data: cnt, backgroundColor: pal.isLight ? 'rgba(217,119,6,0.72)' : 'rgba(245,158,11,0.78)', borderRadius: 3 });
      st.charts.mcHist = new global.Chart(histCanvas.getContext('2d'), {
        type: 'bar',
        data: { labels, datasets },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          interaction: { mode: 'index', intersect: false },
          plugins: {
            legend: { labels: { color: pal.text, boxWidth: 12, font: { size: 11 } } },
            tooltip: { backgroundColor: pal.tooltipBg, borderColor: pal.tooltipBorder, borderWidth: 1 },
          },
          scales: {
            x: { ticks: { color: pal.text, maxTicksLimit: 8, font: { size: 10 } }, grid: { display: false } },
            y: { ticks: { color: pal.text, font: { size: 10 } }, grid: { color: pal.grid } },
          }
        },
        plugins: [ruinLinePlugin],
      });
    }
  }

  function renderWfoChartJS(wins) {
    const canvas = st.root && st.root.querySelector('#bt-wfo-canvas');
    if (!canvas || !global.Chart || !wins || !wins.length) return;
    const pal = themePalette();
    st.charts.wfo = new global.Chart(canvas.getContext('2d'), {
      type: 'bar',
      data: {
        labels: wins.map(w => `Fold ${w.window} (${String(w.oos_start || '').slice(0, 7)})`),
        datasets: [
          { label: 'In-Sample Exp (R)', data: wins.map(w => Number(w.is_exp || 0)), backgroundColor: pal.cobalt, borderRadius: 4 },
          { label: 'Out-of-Sample Exp (R)', data: wins.map(w => Number(w.oos_exp || 0)), backgroundColor: pal.amber, borderRadius: 4 },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: {
          legend: { labels: { color: pal.text, boxWidth: 12, font: { size: 11 } } },
          tooltip: {
            backgroundColor: pal.tooltipBg, borderColor: pal.tooltipBorder, borderWidth: 1,
            callbacks: { label: item => ` ${item.dataset.label}: ${Number(item.raw) >= 0 ? '+' : ''}${Number(item.raw).toFixed(3)}R` },
          }
        },
        scales: {
          x: { ticks: { color: pal.text, font: { size: 10.5 } }, grid: { display: false } },
          y: { ticks: { color: pal.text, callback: v => (v > 0 ? '+' : '') + Number(v).toFixed(2) + 'R', font: { size: 10.5 } }, grid: { color: pal.grid } },
        }
      }
    });
  }

  function renderActiveCharts(j, rep) {
    destroyCharts();
    if (!j || st.view !== 'detail') return;
    const ph = j.phases || {};
    if (st.tab === 'overview') {
      renderEquityChartJS(j, rep);
    } else if (st.tab === 'monte_carlo') {
      const mm = (ph.monte_carlo || {}).metrics || {};
      const tradesR = (rep && Array.isArray(rep.equity_curve)) ? rep.equity_curve.map(t => Number(t.net_r || 0)) : [];
      const customSim = (st.mcCustom && st.mcJobId === j.job_id) ? st.mcCustom : null;
      const diagSim = (!mm.equity_fan && tradesR.length >= 5) ? simulateMcClient(tradesR, st.mcCfg) : null;
      const activeSim = customSim || diagSim;
      const fanData = activeSim ? activeSim.equity_fan : mm.equity_fan;
      const histData = activeSim ? activeSim.dd_hist : mm.dd_hist;
      const fanModeUsed = activeSim ? activeSim.mode : 'block';
      renderMcChartsJS(fanData, st.mcCfg.spaghetti, fanModeUsed, histData, st.mcCfg.ruinPct);
    } else if (st.tab === 'wfo') {
      const wins = ((ph.wfo || {}).detail || {}).windows || [];
      renderWfoChartJS(wins);
    }
  }

  function equitySVG(eq) {
    if (!eq || eq.length < 2) return '<div class="bt-note">Equity curve appears when trades exist.</div>';
    const W = 680, H = 190, PL = 48, PR = 14, PT = 14, PB = 18;
    const ys = eq.map(p => Array.isArray(p) ? p[1] : p.cum_r), mn = Math.min(0, ...ys), mx = Math.max(0.001, ...ys);
    const X = i => PL + (W - PL - PR) * i / (eq.length - 1);
    const Y = v => H - PB - (H - PT - PB) * (v - mn) / ((mx - mn) || 1);
    const pts = eq.map((p, i) => `${X(i).toFixed(1)},${Y(Array.isArray(p) ? p[1] : p.cum_r).toFixed(1)}`).join(' ');
    const area = `${X(0).toFixed(1)},${Y(0).toFixed(1)} ${pts} ${X(eq.length - 1).toFixed(1)},${Y(0).toFixed(1)}`;
    const up = ys[ys.length - 1] >= 0;
    const col = up ? 'var(--green)' : 'var(--red)';
    const fill = up ? 'rgba(16,185,129,0.12)' : 'rgba(239,68,68,0.12)';
    const fmtR = v => (v > 0 ? '+' : '') + v.toFixed(1) + 'R';
    const yTicks = [...new Set([mx, 0, mn].map(v => +v.toFixed(2)))].map(v =>
      `<line x1="${PL}" x2="${W - PR}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}" stroke="${v === 0 ? 'var(--border-strong)' : 'var(--border-subtle)'}" ${v === 0 ? 'stroke-dasharray="3 4"' : ''}/>` +
      `<text x="${PL - 6}" y="${(Y(v) + 3.5).toFixed(1)}" text-anchor="end" font-size="10" font-family="var(--font-mono)" fill="var(--text-muted)">${fmtR(v)}</text>`
    ).join('');
    return `<svg viewBox="0 0 ${W} ${H}" width="100%" height="190" preserveAspectRatio="none">${yTicks}
      <polygon fill="${fill}" points="${area}"/>
      <polyline fill="none" stroke="${col}" stroke-width="2.2" points="${pts}"/></svg><div class="bt-note">Cumulative net R (after spread, slippage, commission &amp; swap)</div>`;
  }

  function mcFanSVG(fan, showSpaghetti, customMode) {
    const f = fan && (fan[customMode] || fan.block || fan.iid);
    if (!f || !f.p50 || f.p50.length < 2) return '';
    const W = 680, H = 195, PL = 48, PR = 14, PT = 14, PB = 18;
    const paths = showSpaghetti && Array.isArray(fan.sample_paths) ? fan.sample_paths : [];
    const all = [...f.p5, ...f.p95];
    if (paths.length) paths.forEach(p => p.forEach(v => all.push(v)));
    const mn = Math.min(0, ...all), mx = Math.max(0.01, ...all);
    const n = f.p50.length;
    const X = i => PL + (W - PL - PR) * i / (n - 1);
    const Y = v => H - PB - (H - PT - PB) * (v - mn) / ((mx - mn) || 1);
    const band = (hi, lo) => [
      ...hi.map((v, i) => `${X(i).toFixed(1)},${Y(v).toFixed(1)}`),
      ...lo.slice().reverse().map((v, i) => `${X(n - 1 - i).toFixed(1)},${Y(v).toFixed(1)}`),
    ].join(' ');
    const spLines = paths.map(p =>
      `<polyline fill="none" stroke="rgba(148,163,184,0.18)" stroke-width="0.9" points="${p.map((v, i) => `${X(i).toFixed(1)},${Y(v).toFixed(1)}`).join(' ')}"/>`
    ).join('');
    const med = f.p50.map((v, i) => `${X(i).toFixed(1)},${Y(v).toFixed(1)}`).join(' ');
    const zeroY = Y(0).toFixed(1);
    return `<svg viewBox="0 0 ${W} ${H}" width="100%" height="195" preserveAspectRatio="none">
      <line x1="${PL}" x2="${W - PR}" y1="${zeroY}" y2="${zeroY}" stroke="var(--border-strong)" stroke-dasharray="3 4"/>
      ${spLines}
      <polygon fill="rgba(59,130,246,0.16)" points="${band(f.p95, f.p5)}"/>
      <polygon fill="rgba(59,130,246,0.32)" points="${band(f.p75, f.p25)}"/>
      <polyline fill="none" stroke="#f59e0b" stroke-width="2.2" points="${med}"/>
      <text x="${PL - 6}" y="${(Y(mx) + 4).toFixed(1)}" text-anchor="end" font-size="10" fill="var(--text-muted)">${num(mx, 1)}R</text>
      <text x="${PL - 6}" y="${zeroY}" text-anchor="end" font-size="10" fill="var(--text-muted)">0R</text>
      <text x="${PL - 6}" y="${(Y(mn) + 2).toFixed(1)}" text-anchor="end" font-size="10" fill="var(--text-muted)">${num(mn, 1)}R</text>
    </svg><div class="bt-note">${esc((customMode || 'block').toUpperCase())} Equity Fan (5–95th outer · 25–75th inner · Amber median R${paths.length ? ` · ${paths.length} raw paths` : ''})</div>`;
  }

  function mcHistSVG(h, ruinLimitPct) {
    if (!h || !h.edges_pct || !h.block_counts || !h.block_counts.length) return '';
    const W = 680, H = 148, PL = 36, PR = 12, PT = 14, PB = 22;
    const cnt = h.block_counts, icnt = h.iid_counts || [];
    const mx = Math.max(1, ...cnt, ...icnt);
    const bw = (W - PL - PR) / cnt.length;
    const bars = cnt.map((v, i) => {
      const bh = ((H - PT - PB) * v) / mx, x = PL + i * bw;
      const ibh = icnt[i] != null ? ((H - PT - PB) * icnt[i]) / mx : 0;
      return `${ibh ? `<rect x="${(x + 1).toFixed(1)}" y="${(H - PB - ibh).toFixed(1)}" width="${Math.max(2, bw * 0.45).toFixed(1)}" height="${ibh.toFixed(1)}" fill="rgba(59,130,246,0.55)"/>` : ''}` +
        `<rect x="${(x + bw * 0.45).toFixed(1)}" y="${(H - PB - bh).toFixed(1)}" width="${Math.max(2, bw * 0.45).toFixed(1)}" height="${bh.toFixed(1)}" fill="rgba(245,158,11,0.75)"/>`;
    }).join('');
    const maxEdge = Number(h.edges_pct[h.edges_pct.length - 1] || 1);
    const minEdge = Number(h.edges_pct[0] || 0);
    let limitLine = '';
    if (ruinLimitPct != null && isFinite(ruinLimitPct) && ruinLimitPct >= minEdge && ruinLimitPct <= maxEdge && maxEdge > minEdge) {
      const lx = PL + ((ruinLimitPct - minEdge) / (maxEdge - minEdge)) * (W - PL - PR);
      limitLine = `<line x1="${lx.toFixed(1)}" x2="${lx.toFixed(1)}" y1="${PT - 2}" y2="${H - PB}" stroke="#ef4444" stroke-width="1.6" stroke-dasharray="4 3"/>` +
        `<text x="${Math.min(W - PR - 4, lx + 4).toFixed(1)}" y="${PT + 7}" font-size="10" font-weight="700" fill="#ef4444">Limit ${num(ruinLimitPct, 1)}%</text>`;
    }
    return `<svg viewBox="0 0 ${W} ${H}" width="100%" height="148" preserveAspectRatio="none">${bars}${limitLine}
      <text x="${PL}" y="${H - 5}" font-size="10" fill="var(--text-muted)">${num(minEdge, 0)}%</text>
      <text x="${W - PR}" y="${H - 5}" text-anchor="end" font-size="10" fill="var(--text-muted)">${num(maxEdge, 1)}% Max DD</text>
    </svg><div class="bt-note">Drawdown Histogram · ${icnt.length ? 'Blue: IID · ' : ''}Amber: Simulated Max DD · Red dashed: Prop / Ruin Limit</div>`;
  }

  function simulateMcClient(rVals, opts) {
    const N = rVals ? rVals.length : 0;
    if (N < 5) return null;
    const S = Math.max(200, Math.min(10000, parseInt(opts.sims, 10) || 2000));
    const riskPct = Math.max(0.1, Math.min(10.0, Number(opts.riskPct) || 1.0));
    const ruinPct = Math.max(1.0, Math.min(90.0, Number(opts.ruinPct) || 10.0));
    const mode = ['block', 'bootstrap', 'shuffle', 'skip'].includes(opts.mode) ? opts.mode : 'block';
    let seed = 1337;
    const rnd = () => { seed = (seed + 0x6D2B79F5) | 0; let t = Math.imul(seed ^ (seed >>> 15), 1 | seed); t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t; return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };

    const kPts = Math.min(N, 60);
    const fanIdx = Array.from({ length: kPts }, (_, i) => Math.round(i * (N - 1) / Math.max(kPts - 1, 1)));
    const blockLen = Math.max(2, Math.round(Math.sqrt(N)));
    const fanCols = Array.from({ length: kPts }, () => new Float64Array(S));
    const dds = new Float64Array(S);
    const fins = new Float64Array(S);
    const samplePaths = [];
    const nSample = 120;
    let ruinCnt = 0, lossCnt = 0;
    const row = new Float64Array(N);

    for (let s = 0; s < S; s++) {
      if (mode === 'block') {
        let k = 0;
        while (k < N) {
          const st0 = Math.floor(rnd() * N);
          for (let j0 = 0; j0 < blockLen && k < N; j0++) row[k++] = rVals[(st0 + j0) % N];
        }
      } else if (mode === 'bootstrap') {
        for (let i = 0; i < N; i++) row[i] = rVals[Math.floor(rnd() * N)];
      } else {
        for (let i = 0; i < N; i++) row[i] = rVals[i];
        for (let i = N - 1; i > 0; i--) {
          const j = Math.floor(rnd() * (i + 1)), tmp = row[i]; row[i] = row[j]; row[j] = tmp;
        }
        if (mode === 'skip') {
          for (let i = 0; i < N; i++) {
            if (rnd() < 0.05) row[i] = 0.0;
            else row[i] -= rnd() * 0.05;
          }
        }
      }
      let cum = 0.0, pk = 0.0, maxDdR = 0.0, fi = 0;
      const sp = s < nSample ? [] : null;
      for (let i = 0; i < N; i++) {
        cum += row[i];
        if (cum > pk) pk = cum;
        const ddR = pk - cum;
        if (ddR > maxDdR) maxDdR = ddR;
        if (fi < kPts && i === fanIdx[fi]) {
          fanCols[fi][s] = cum;
          if (sp) sp.push(Math.round(cum * 1000) / 1000);
          fi++;
        }
      }
      if (sp) samplePaths.push(sp);
      const ddPct = maxDdR * riskPct;
      dds[s] = ddPct;
      fins[s] = cum;
      if (ddPct >= ruinPct) ruinCnt++;
      if (cum <= 0) lossCnt++;
    }

    const qPct = (sortedArr, q) => sortedArr[Math.min(sortedArr.length - 1, Math.floor((q / 100) * sortedArr.length))];
    const bands = { p5: [], p25: [], p50: [], p75: [], p95: [] };
    for (let fi = 0; fi < kPts; fi++) {
      const sorted = Float64Array.from(fanCols[fi]).sort();
      [5, 25, 50, 75, 95].forEach(q => bands['p' + q].push(Math.round(qPct(sorted, q) * 1000) / 1000));
    }
    const sortedDd = Float64Array.from(dds).sort();
    const sortedFin = Float64Array.from(fins).sort();
    const halfSortedDd = Float64Array.from(dds.subarray(0, Math.max(100, Math.floor(S / 2)))).sort();
    const hiDd = Math.max(ruinPct * 1.2, qPct(sortedDd, 99.5), 5.0);
    const nBins = 20;
    const edges = Array.from({ length: nBins + 1 }, (_, i) => Math.round((i * hiDd / nBins) * 100) / 100);
    const bCounts = new Array(nBins).fill(0);
    for (let s = 0; s < S; s++) {
      const bin = Math.min(nBins - 1, Math.max(0, Math.floor((dds[s] / hiDd) * nBins)));
      bCounts[bin]++;
    }
    const dd50Full = qPct(sortedDd, 50), dd50Half = qPct(halfSortedDd, 50);
    return {
      sims: S, riskPct, ruinPct, mode,
      equity_fan: { trade_idx: fanIdx.map(i => i + 1), [mode]: bands, block: bands, sample_paths: samplePaths },
      dd_hist: { edges_pct: edges, block_counts: bCounts, iid_counts: [] },
      summary: {
        dd_p50: dd50Full, dd_p95: qPct(sortedDd, 95),
        fin_p5: qPct(sortedFin, 5), fin_p50: qPct(sortedFin, 50), fin_p95: qPct(sortedFin, 95),
        p_ruin: ruinCnt / S, p_loss: lossCnt / S,
        conv_delta_pct: Math.abs(dd50Full - dd50Half) / Math.max(dd50Full, 1e-6),
      },
    };
  }

  function wfoTimelineBar(w, minMs, spanMs) {
    if (!spanMs || spanMs <= 0 || !w.is_start || !w.oos_start || !w.oos_end) return '';
    const t0 = Date.parse(w.is_start), t1 = Date.parse(w.oos_start), t2 = Date.parse(w.oos_end);
    if (isNaN(t0) || isNaN(t1) || isNaN(t2)) return '';
    const p0 = Math.max(0, Math.min(100, ((t0 - minMs) / spanMs) * 100));
    const p1 = Math.max(p0, Math.min(100, ((t1 - minMs) / spanMs) * 100));
    const p2 = Math.max(p1, Math.min(100, ((t2 - minMs) / spanMs) * 100));
    return `<div class="bt-tl" title="Blue: In-Sample window · Amber: Out-of-Sample test"><i style="left:${p0.toFixed(1)}%;width:${Math.max(1.5, p1 - p0).toFixed(1)}%"></i><b style="left:${p1.toFixed(1)}%;width:${Math.max(1.5, p2 - p1).toFixed(1)}%"></b></div>`;
  }

  function scorecardHTML(sc, perm, cs) {
    if (!sc || sc.total == null) return '';
    const gCls = sc.total >= 80 ? 'pass' : sc.total >= 65 ? 'inconclusive' : 'fail';
    const comps = Object.entries(sc.components || {}).map(([k, v]) => {
      const pct = Math.round(Math.max(0, Math.min(1, Number(v.score || 0))) * 100);
      return `<div class="bt-sc-row"><span>${esc(k)} <small>(${num(v.weight, 0)}%)</small></span>` +
        `<div class="bt-bar sm" style="flex:1"><i style="width:${pct}%"></i></div>` +
        `<b>${num(v.points, 1)}</b></div>`;
    }).join('');
    return `<div class="bt-card" style="margin-top:14px">
      <div class="bt-card-head">
        <span class="bt-card-title">Institutional Robustness Scorecard</span>
        <span class="bt-pill ${gCls}">${num(sc.total, 1)} / 100 · ${esc(sc.grade || '')}</span>
      </div>
      <div class="bt-sc-grid">${comps}</div>
      <div class="bt-note">
        ${perm && perm.p_value != null ? `Sign-Flip Perm p = <b>${num(perm.p_value, 4)}</b> (${perm.significant ? 'significant edge' : 'cannot rule out luck'})` : ''}
        ${cs && cs.breakeven_cost_multiple != null ? ` · Cost Break-Even = <b>${num(cs.breakeven_cost_multiple, 2)}x</b> friction` : ''}
      </div>
    </div>`;
  }

  function checksTable(cs) {
    if (!cs || !cs.length) return '<div class="bt-note">No checks recorded for this phase.</div>';
    return `<table class="bt-t"><thead><tr><th>Check</th><th class="r">Value</th><th class="r">Threshold</th><th class="r">Pass</th></tr></thead><tbody>` +
      cs.map(c => `<tr><td>${esc(c.name)}${c.note ? ` <span class="bt-note">· ${esc(c.note)}</span>` : ''}</td><td class="r">${num(c.value, 3)}</td><td class="r">${esc(c.op)} ${esc(num(c.threshold, 3))}</td><td class="r ${c.ok ? 'bt-ok' : 'bt-bad'}">${c.ok ? '✓' : '✗'}</td></tr>`).join('') + `</tbody></table>`;
  }

  function sensHeatmap(hm) {
    const vals = hm.grid.flat().filter(v => v != null);
    if (!vals.length) return '';
    const mn = Math.min(...vals), mx = Math.max(...vals);
    const color = v => {
      if (v == null) return '#1a1a2e';
      const t = mx === mn ? 0.5 : (v - mn) / (mx - mn);
      const r = t < 0.5 ? 255 : Math.round(255 * (1 - (t - 0.5) * 2));
      const g = t > 0.5 ? 180 : Math.round(180 * t * 2);
      return `rgb(${r},${g},40)`;
    };
    const cellW = Math.max(40, Math.min(76, Math.floor(420 / hm.labels2.length)));
    const fmt = v => v == null ? '–' : v.toFixed(2);
    const rows = hm.grid.map((row, i) => {
      const lbl = typeof hm.labels1[i] === 'number' ? (Number.isInteger(hm.labels1[i]) ? hm.labels1[i] : hm.labels1[i].toFixed(3)) : esc(hm.labels1[i]);
      const cells = row.map((v, j) => {
        const isBase = Math.abs((hm.labels1[i] - hm.baseline.p1)) < 1e-9 && Math.abs((hm.labels2[j] - hm.baseline.p2)) < 1e-9;
        return `<td style="background:${color(v)};width:${cellW}px;text-align:center;font-size:11px;padding:5px 3px;color:#0f172a;font-weight:600;${isBase ? 'outline:2px solid var(--text-primary);' : ''}">${fmt(v)}</td>`;
      }).join('');
      return `<tr><td style="font-size:11px;padding:4px 8px;white-space:nowrap;color:var(--text-secondary)">${lbl}</td>${cells}</tr>`;
    }).join('');
    const headers = hm.labels2.map(v => `<th style="font-size:11px;width:${cellW}px;text-align:center;padding:4px">${typeof v === 'number' ? (Number.isInteger(v) ? v : v.toFixed(3)) : esc(v)}</th>`).join('');
    return `<div class="bt-note" style="margin-top:14px"><b>2-D Sensitivity Heatmap</b> · <code>${esc(hm.param1)}</code> × <code>${esc(hm.param2)}</code></div>
    <div style="overflow-x:auto;margin-top:6px"><table style="border-collapse:collapse"><thead><tr><th></th>${headers}</tr></thead><tbody>${rows}</tbody></table></div>`;
  }

  /* ---------- Dedicated Report Page Renderer ---------- */
  function renderReportTab(j) {
    const ph = j.phases || {}, m = (ph.backtest || {}).metrics || {}, live = j.live || {};
    const rep = (st.report && st.reportId === j.job_id) ? st.report : null;
    const tab = st.tab || 'overview';

    if (tab === 'overview') {
      const tb = rep && rep.trade_breakdown;
      const cap = rep && rep.capital_and_leverage_suitability;
      const tiles = [
        ['Trades', live.trades != null ? live.trades : m.trades, 0, false, 'Total executed trades (aim for >= 100 for statistical reliability)'],
        ['Net R', live.cum_r != null ? live.cum_r : m.total_r, 2, true, 'Cumulative net profit/loss in risk units after spread, commission & swap'],
        ['Expectancy R', m.expectancy_r, 3, true, 'Average net R earned per trade (> +0.15R is healthy)'],
        ['Profit Factor', m.profit_factor, 2, false, 'Gross wins divided by gross losses (> 1.3 is healthy)'],
        ['Max DD %', m.max_dd_pct, 2, false, 'Closed-trade peak-to-trough equity drawdown'],
        ['MTM Max DD %', m.mtm_max_dd_pct, 2, false, 'Mark-to-market intrabar peak-to-trough drawdown (compare to prop-firm 10% limit)'],
        ['Sharpe / Sortino', `${num(m.sharpe, 2)} / ${num(m.sortino, 2)}`, null, false, 'Risk-adjusted return vs total volatility / downside volatility'],
        ['Return %', m.return_pct, 2, true, 'Net account return over backtest period'],
      ].map(t => `<div class="bt-tile" title="${esc(t[4] || '')}"><div class="l">${t[0]}</div><div class="v">${t[2] === null ? esc(t[1]) : (t[3] ? sgn(t[1], t[2]) : num(t[1], t[2]))}</div></div>`).join('');

      const sideTbl = tb ? `<div class="bt-card" style="margin-top:14px">
        <div class="bt-card-head"><span class="bt-card-title">Overall / Longs / Shorts Trade Breakdown</span></div>
        <div class="bt-scroll"><table class="bt-t"><thead><tr><th>Category</th><th class="r">Trades</th><th class="r">Wins</th><th class="r">Losses</th><th class="r">Win Rate</th><th class="r">Total R</th><th class="r">Expectancy</th><th class="r">PF</th><th class="r">Return %</th></tr></thead><tbody>
          ${[['Overall', tb.overall], ['Longs', tb.longs], ['Shorts', tb.shorts]].map(([lbl, s]) => `<tr>
            <td><b>${lbl}</b></td><td class="r">${esc(s.trades)}</td><td class="r pos">${esc(s.wins)}</td><td class="r neg">${esc(s.losses)}</td>
            <td class="r">${num(s.win_rate_pct, 1)}%</td><td class="r">${sgn(s.total_r, 2, 'R')}</td><td class="r">${sgn(s.expectancy_r, 3, 'R')}</td>
            <td class="r">${num(s.profit_factor, 2)}</td><td class="r">${sgn(s.return_pct, 2, '%')}</td></tr>`).join('')}
        </tbody></table></div></div>` : '';

      const capCard = cap ? `<div class="bt-card" style="margin-top:14px">
        <div class="bt-card-head"><span class="bt-card-title">Capital &amp; Leverage Suitability</span><span class="bt-pill ${cap.prop_firm_10pct_dd_compatible ? 'pass' : 'inconclusive'}">${cap.prop_firm_10pct_dd_compatible ? 'Prop-Firm 10% DD Compatible' : 'High DD Profile'}</span></div>
        <div class="bt-tiles">
          <div class="bt-tile"><div class="l">Tested Deposit</div><div class="v">$${num(cap.tested_deposit_usd, 0)}</div></div>
          <div class="bt-tile"><div class="l">Min Viable Capital</div><div class="v">$${num(cap.minimum_viable_capital_usd, 0)}</div></div>
          <div class="bt-tile"><div class="l">Suitable Capital</div><div class="v pos">$${num(cap.recommended_capital_usd, 0)}</div></div>
          <div class="bt-tile"><div class="l">Suitable Leverage</div><div class="v">1:${esc(cap.recommended_leverage)} <span class="bt-note">(max 1:${esc(cap.max_safe_leverage)})</span></div></div>
        </div>
        <div class="bt-note">${esc(cap.sizing_note)}</div>
      </div>` : '';

      const councilCard = (j.council && (j.council.summary || (j.council.suggestions && j.council.suggestions.length))) ? `<div class="bt-card" style="margin-top:14px">
        <div class="bt-card-head">
          <span class="bt-card-title">AI Council Verdict &amp; Suggestions</span>
          <span class="bt-pill ${j.council.status === 'received' ? 'pass' : 'inconclusive'}">${esc(j.council.status || 'reviewed')}</span>
        </div>
        ${j.council.summary ? `<div class="bt-note" style="margin-bottom:10px">${esc(j.council.summary)}</div>` : ''}
        ${(j.council.suggestions && j.council.suggestions.length) ? `
          <div class="bt-scroll"><table class="bt-t"><thead><tr><th>Parameter</th><th>Suggested Value</th><th>Rationale</th></tr></thead><tbody>
            ${j.council.suggestions.map(s => `<tr><td><code>${esc(s.param)}</code></td><td><b>${esc(s.value)}</b></td><td>${esc(s.rationale || '')}</td></tr>`).join('')}
          </tbody></table></div>
          <div style="margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">
            <button type="button" class="bt-btn" id="bt-accept-council">✨ Accept Suggestions → Clone Child &amp; Backtest</button>
            <span class="bt-note">Creates a new unapproved child version without touching the original strategy.</span>
          </div>` : ''}
      </div>` : '';

      const sc = (rep && rep.robustness_scorecard && rep.robustness_scorecard.total != null)
        ? rep.robustness_scorecard
        : (((ph.sensitivity || {}).detail || {}).scorecard || (ph.sensitivity || {}).metrics?.scorecard || null);
      const mcM = (ph.monte_carlo || {}).metrics || {};
      const scCard = scorecardHTML(sc, mcM.permutation, mcM.cost_stress_curve);

      const btDet = (ph.backtest || {}).detail || {};
      const byStrat = btDet.by_strategy || m.by_strategy || null;
      const divInfo = btDet.diversification || m.diversification || null;
      const corrMat = btDet.correlation_matrix || null;
      const skPort = btDet.skipped_portfolio || m.skipped_portfolio || null;
      const multiCard = (byStrat && Object.keys(byStrat).length >= 2) ? `<div class="bt-card" style="margin-top:14px">
        <div class="bt-card-head">
          <span class="bt-card-title">Multi-Strategy Account Attribution &amp; Diversification</span>
          ${divInfo ? `<span class="bt-pill ${divInfo.dd_reduction_pct >= 0 ? 'pass' : 'inconclusive'}">DD Reduction: ${divInfo.dd_reduction_pct >= 0 ? '-' : '+'}${num(Math.abs(divInfo.dd_reduction_pct), 2)}% · Sharpe ${num(divInfo.combined_sharpe, 2)} vs ${num(divInfo.best_single_sharpe, 2)}</span>` : ''}
        </div>
        <div class="bt-scroll"><table class="bt-t"><thead><tr><th>Strategy</th><th>Symbol</th><th>TF</th><th class="r">Trades</th><th class="r">WR</th><th class="r">Exp R</th><th class="r">PF</th><th class="r">Max DD</th><th class="r">Return</th></tr></thead><tbody>
          ${Object.values(byStrat).map(v => `<tr><td><b>${esc(v.strategy_name || v.strategy_ref)}</b></td><td>${esc(v.symbol)}</td><td>${esc(v.timeframe || '–')}</td><td class="r">${esc(v.trades)}</td><td class="r">${num(v.win_rate, 1)}%</td><td class="r">${sgn(v.expectancy_r, 3, 'R')}</td><td class="r">${num(v.profit_factor, 2)}</td><td class="r">${num(v.max_dd_pct, 2)}%</td><td class="r">${sgn(v.return_pct, 2, '%')}</td></tr>`).join('')}
        </tbody></table></div>
        ${skPort ? `<div class="bt-note" style="margin-top:8px">Portfolio Filter Skips: Max-Open=<b>${esc(skPort.max_total_open || 0)}</b> · Heat=<b>${esc(skPort.portfolio_heat || 0)}</b> · Corr=<b>${esc(skPort.correlation || 0)}</b> · Margin=<b>${esc(skPort.margin || 0)}</b></div>` : ''}
        ${corrMat && Object.keys(corrMat).length >= 2 ? `<div class="bt-scroll" style="margin-top:10px"><table class="bt-t"><thead><tr><th>Daily Corr</th>${Object.keys(corrMat).map(k => `<th class="r">${esc(k.split('::')[0])}</th>`).join('')}</tr></thead><tbody>
          ${Object.entries(corrMat).map(([k1, row]) => `<tr><td><b>${esc(k1)}</b></td>${Object.values(row).map(val => `<td class="r">${num(val, 2)}</td>`).join('')}</tr>`).join('')}
        </tbody></table></div>` : ''}
      </div>` : '';

      return `<div class="bt-tiles">${tiles}</div>
        ${buildEquityCardHTML(j, rep)}
        ${multiCard}${scCard}${councilCard}${sideTbl}${capCard}`;
    }

    if (tab === 'is_oos') {
      const p = ph.backtest || {}, io = (p.detail || {}).is_oos || {};
      if (io.error) return `<div class="bt-banner err">${esc(io.error)}</div>`;
      const hs = (st.job && st.job.holdout) || {};   // holdout is evaluated after Phases 2-4 and stored on the job snapshot
      const im = io.is_metrics || {}, om = hs.metrics || {}, ha = hs.audit || {};
      return `${checksTable(p.checks)}
        ${hs.status ? `<div class="bt-banner ${hs.status === 'PASS' ? 'ok' : hs.status === 'FAIL' ? 'err' : 'warn'}"><b>Frozen holdout: ${esc(hs.status)}</b>${hs.reason ? ' — ' + esc(hs.reason) : ''}${ha.required_t != null ? ` · required t ≥ ${esc(ha.required_t)} (${esc(ha.global_peeks)} look(s) in total)` : ''}</div>${checksTable(hs.checks)}` : ''}
        <div class="bt-is-oos-wrap">
          <div class="bt-note"><b>Chronological IS / OOS Split</b> · ${esc(io.is_pct ?? 70)}% IS / ${100 - (io.is_pct ?? 70)}% OOS · WFE: <b>${num(io.wfe, 3)}</b>
            ${ha.holdout_hash ? (ha.eval_index != null ? ` · Holdout peeks: <b>${esc(ha.eval_index)}/${esc(ha.max_evals)}</b> ${ha.tainted ? '<span class="bt-bad">(TAINTED)</span>' : '<span class="bt-ok">(clean)</span>'}` : ` · Holdout look: <span class="bt-ok">not spent</span>`) : ''}
          </div>
          <table class="bt-t bt-is-oos-tbl"><thead><tr><th>Metric</th><th class="r">In-Sample</th><th class="r">Frozen Holdout</th></tr></thead><tbody>
            <tr><td>Trades</td><td class="r">${esc(im.trades ?? '–')}</td><td class="r">${esc(om.trades ?? '–')}</td></tr>
            <tr><td>Expectancy (R)</td><td class="r">${sgn(im.expectancy_r, 3)}</td><td class="r">${sgn(om.expectancy_r, 3)}</td></tr>
            <tr><td>Profit Factor</td><td class="r">${num(im.profit_factor, 2)}</td><td class="r">${num(om.profit_factor, 2)}</td></tr>
            <tr><td>Win Rate</td><td class="r">${num(im.win_rate, 1)}%</td><td class="r">${num(om.win_rate, 1)}%</td></tr>
            <tr><td>Return %</td><td class="r">${sgn(im.return_pct, 2, '%')}</td><td class="r">${sgn(om.return_pct, 2, '%')}</td></tr>
            <tr><td>Max DD %</td><td class="r">${num(im.max_dd_pct, 2)}%</td><td class="r">${num(om.max_dd_pct, 2)}%</td></tr>
          </tbody></table>
        </div>`;
    }

    if (tab === 'monte_carlo') {
      const p = ph.monte_carlo || {}, mm = p.metrics || {}, iid = mm.iid || {}, blk = mm.block || {};
      const perm = mm.permutation || {}, cs = mm.cost_stress_curve || {}, sz = mm.sizing_compare || {}, cvg = mm.convergence || {};
      const shuf = mm.shuffle || {}, skn = mm.skip_noise || {};
      const tradesR = (rep && Array.isArray(rep.equity_curve)) ? rep.equity_curve.map(t => Number(t.net_r || 0)) : [];
      const customSim = (st.mcCustom && st.mcJobId === j.job_id) ? st.mcCustom : null;
      const diagSim = (!mm.equity_fan && tradesR.length >= 5) ? simulateMcClient(tradesR, st.mcCfg) : null;
      const activeSim = customSim || diagSim;
      const fanData = activeSim ? activeSim.equity_fan : mm.equity_fan;
      const histData = activeSim ? activeSim.dd_hist : mm.dd_hist;
      const fanModeUsed = activeSim ? activeSim.mode : 'block';
      const mcInteractiveCard = tradesR.length >= 5 ? `<div class="bt-card" style="margin-top:14px">
        <div class="bt-card-head">
          <span class="bt-card-title">Interactive Monte Carlo What-If Simulator</span>
          <span class="bt-note">${customSim ? `Live Simulation (${esc(customSim.sims)} paths · ${esc(customSim.mode)} · ${num(customSim.riskPct, 2)}% risk)` : (diagSim ? 'Diagnostic preview from Phase 1 trades (Phase 2 skipped)' : 'Adjust risk, prop DD limit, mode, or spaghetti paths')}</span>
        </div>
        <div class="bt-mc-controls">
          <div class="bt-field"><label for="bt-mc-sims">MC Sims</label><input id="bt-mc-sims" type="number" min="200" max="10000" step="200" value="${esc(st.mcCfg.sims)}"></div>
          <div class="bt-field"><label for="bt-mc-risk">Risk / Trade (%)</label><input id="bt-mc-risk" type="number" min="0.1" max="10" step="0.1" value="${esc(st.mcCfg.riskPct)}"></div>
          <div class="bt-field"><label for="bt-mc-ruin">Prop / Ruin DD Limit (%)</label><input id="bt-mc-ruin" type="number" min="1" max="80" step="0.5" value="${esc(st.mcCfg.ruinPct)}"></div>
          <div class="bt-field"><label for="bt-mc-mode">Fan Mode</label><select id="bt-mc-mode">
            ${['block', 'bootstrap', 'shuffle', 'skip'].map(md => `<option value="${md}" ${st.mcCfg.mode === md ? 'selected' : ''}>${md}</option>`).join('')}
          </select></div>
          <div style="display:flex;gap:8px;align-items:center">
            <button type="button" class="bt-btn" id="bt-mc-run">Simulate</button>
            ${customSim ? '<button type="button" class="bt-btn ghost sm" id="bt-mc-reset">Reset</button>' : ''}
          </div>
        </div>
        <label class="bt-check-inline"><input id="bt-mc-spaghetti" type="checkbox" ${st.mcCfg.spaghetti ? 'checked' : ''}> Show 120 raw simulated equity paths (spaghetti overlay)</label>
        ${activeSim && activeSim.summary ? `<div class="bt-note">Simulated ${esc(activeSim.sims)} paths: Median Final <b>${sgn(activeSim.summary.fin_p50, 1, 'R')}</b> (p5: ${sgn(activeSim.summary.fin_p5, 1, 'R')}) · DD p50/p95: <b>${num(activeSim.summary.dd_p50, 1)}% / ${num(activeSim.summary.dd_p95, 1)}%</b> · P(DD ≥ ${num(activeSim.ruinPct, 1)}%): <b class="${activeSim.summary.p_ruin > 0.05 ? 'neg' : 'pos'}">${num(activeSim.summary.p_ruin * 100, 1)}%</b> · Convergence Δ ${num(activeSim.summary.conv_delta_pct * 100, 1)}%</div>` : ''}
      </div>` : '';
      const csRows = Object.entries(cs.rows || {}).map(([k, v]) =>
        `<tr><td><b>${esc(k)}</b></td><td class="r">${sgn(v.expectancy_r, 3, 'R')}</td><td class="r">${sgn(v.total_r, 2, 'R')}</td><td class="r">${num(v.profit_factor, 2)}</td><td class="r">${num(v.max_dd_pct, 2)}%</td></tr>`
      ).join('');
      const szRows = Object.entries(sz).map(([k, v]) =>
        `<tr><td><b>${esc(k)}</b></td><td class="r">${num(v.median_mult, 2)}x</td><td class="r">${num(v.p5_mult, 2)}x</td><td class="r">${num(v.worst5_dd_pct, 2)}%</td><td class="r">${num((v.ruin_prob || 0) * 100, 2)}%</td></tr>`
      ).join('');
      return `${p.reason ? `<div class="bt-banner warn">${esc(p.reason)}</div>` : ''}${checksTable(p.checks)}
        <div class="bt-tiles" style="margin-top:12px">
          <div class="bt-tile" title="5th / 50th / 95th percentile trade expectancy under IID trade resampling"><div class="l">IID Exp p5 / p50 / p95</div><div class="v">${num(iid.exp_p5, 3)} / ${num(iid.exp_p50, 3)} / ${num(iid.exp_p95, 3)}</div></div>
          <div class="bt-tile" title="Median and 95th-percentile max drawdown under IID trade resampling"><div class="l">IID DD p50 / p95</div><div class="v">${num(iid.dd_p50, 1)}% / ${num(iid.dd_p95, 1)}%</div></div>
          <div class="bt-tile" title="95th-percentile drawdown preserving trade-cluster / losing-streak autocorrelation"><div class="l">Block DD p95</div><div class="v">${num(blk.dd_p95, 1)}%</div></div>
          <div class="bt-tile" title="Probability of hitting the validation ruin drawdown threshold"><div class="l">P(Ruin) IID / Block</div><div class="v">${num((iid.p_ruin || 0) * 100, 2)}% / ${num((blk.p_ruin || 0) * 100, 2)}%</div></div>
          ${perm.p_value != null ? `<div class="bt-tile" title="Sign-flip permutation p < 0.05 means edge is unlikely due to random direction luck"><div class="l">Sign-Flip Perm p</div><div class="v ${perm.significant ? 'pos' : 'neg'}">${num(perm.p_value, 4)}</div></div>` : ''}
          ${cs.breakeven_cost_multiple != null ? `<div class="bt-tile" title="How many times higher spreads/commissions can grow before net expectancy drops to zero"><div class="l">Break-Even Cost Mult</div><div class="v">${num(cs.breakeven_cost_multiple, 2)}x</div></div>` : ''}
        </div>
        ${mcInteractiveCard}
        ${fanData ? `<div class="bt-card" style="margin-top:14px">
          <div class="bt-card-head"><span class="bt-card-title">${customSim ? 'Simulated Equity Fan (Interactive)' : (diagSim ? 'Diagnostic Monte Carlo Preview (Phase 2 Skipped)' : 'Monte Carlo Equity Fan (Interactive)')}</span><span class="bt-note">${!activeSim && cvg.converged != null ? (cvg.converged ? 'Converged' : 'Low Convergence') : 'Hover for exact percentiles'}</span></div>
          <div class="bt-canvas-wrap" style="height:240px"><canvas id="bt-mc-fan-canvas"></canvas></div>
          <div class="bt-card-head" style="margin-top:14px"><span class="bt-card-title">Max Drawdown Distribution vs Ruin Limit</span><span class="bt-note">Prop / Ruin Threshold: ${num(st.mcCfg.ruinPct, 1)}%</span></div>
          <div class="bt-canvas-wrap" style="height:190px"><canvas id="bt-mc-hist-canvas"></canvas></div>
        </div>` : '<div class="bt-banner warn" style="margin-top:12px">Monte Carlo visualization unavailable (fewer than 5 trades recorded).</div>'}
        ${(shuf.dd_p95 != null || skn.dd_p95 != null) ? `<div class="bt-note" style="margin-top:8px">Shuffle order-DD p95: <b>${num(shuf.dd_p95, 1)}%</b> · Skip+Noise (${Math.round((skn.drop_frac || 0) * 100)}% drop + slip) DD p95: <b>${num(skn.dd_p95, 1)}%</b>, Exp p5: <b>${num(skn.exp_p5, 3)}R</b></div>` : ''}
        ${csRows ? `<div class="bt-card" style="margin-top:14px"><div class="bt-card-head"><span class="bt-card-title">Cost Stress Sweep (1x–5x Friction)</span><span class="bt-note">Break-even: ${cs.breakeven_cost_multiple != null ? num(cs.breakeven_cost_multiple, 2) + 'x' : 'unbounded (zero cost)'}</span></div><div class="bt-scroll"><table class="bt-t"><thead><tr><th>Cost</th><th class="r">Exp (R)</th><th class="r">Total (R)</th><th class="r">PF</th><th class="r">Max DD %</th></tr></thead><tbody>${csRows}</tbody></table></div></div>` : ''}
        ${szRows ? `<div class="bt-card" style="margin-top:14px"><div class="bt-card-head"><span class="bt-card-title">Bet Sizing Comparison (Block MC)</span></div><div class="bt-scroll"><table class="bt-t"><thead><tr><th>Method</th><th class="r">Median Mult</th><th class="r">P5 Mult</th><th class="r">Worst-5% DD</th><th class="r">P(Ruin)</th></tr></thead><tbody>${szRows}</tbody></table></div></div>` : ''}`;
    }

    if (tab === 'wfo') {
      const p = ph.wfo || {}, wm = p.metrics || {}, wins = (p.detail && p.detail.windows) || [];
      const allTs = wins.flatMap(w => [Date.parse(w.is_start), Date.parse(w.oos_end)]).filter(v => !isNaN(v));
      const minMs = allTs.length ? Math.min(...allTs) : 0;
      const spanMs = allTs.length ? Math.max(1, Math.max(...allTs) - minMs) : 0;
      return `${p.reason ? `<div class="bt-banner warn">${esc(p.reason)}</div>` : ''}${checksTable(p.checks)}
        ${wm.param_stability != null ? `<div class="bt-tiles" style="margin-top:10px">
          <div class="bt-tile" title="Out-of-sample expectancy divided by in-sample expectancy (>= 0.4–0.5 shows edge holds on unseen bars)"><div class="l">Walk-Forward Efficiency</div><div class="v">${num(wm.wfe, 3)}</div></div>
          <div class="bt-tile" title="Consistency of winning parameters chosen across WFO folds"><div class="l">Parameter Stability</div><div class="v ${wm.param_stability >= 0.6 ? 'pos' : ''}">${num(wm.param_stability * 100, 0)}%</div></div>
          <div class="bt-tile"><div class="l">Selection Mode</div><div class="v">${wm.plateau_selection ? 'Plateau-Weighted' : 'Peak IS'}</div></div>
        </div>` : ''}
        ${wins.length ? `<div class="bt-card" style="margin-top:12px"><div class="bt-card-head"><span class="bt-card-title">In-Sample vs Out-of-Sample Fold Expectancy (R)</span></div><div class="bt-canvas-wrap" style="height:210px"><canvas id="bt-wfo-canvas"></canvas></div></div>` : ''}
        ${wins.length ? `<div class="bt-scroll" style="margin-top:12px"><table class="bt-t"><thead><tr><th>#</th><th>IS Start</th><th>OOS Window</th><th>Timeline (IS / OOS)</th><th class="r">IS R</th><th class="r">OOS R</th><th class="r">WFE</th><th class="r">OOS Trades</th><th class="r">Default R</th><th>Chosen Params</th></tr></thead><tbody>
          ${wins.map(w => {
            const wfe = (Number(w.is_exp) > 0 && w.oos_exp != null) ? (Number(w.oos_exp) / Number(w.is_exp)) : null;
            const chEntries = Object.entries(w.chosen || {}).map(([k, v]) => `${k}=${v}`).join(', ');
            return `<tr><td>${esc(w.window)}</td><td>${esc(w.is_start)}</td><td>${esc(w.oos_start)} → ${esc(w.oos_end)}</td><td>${wfoTimelineBar(w, minMs, spanMs)}</td><td class="r">${sgn(w.is_exp, 3)}</td><td class="r">${sgn(w.oos_exp, 3)}</td><td class="r">${wfe == null ? '–' : num(wfe, 2)}</td><td class="r">${esc(w.oos_trades)}</td><td class="r">${sgn(w.oos_default_exp, 3)}</td><td><span class="bt-note">${esc(chEntries || 'defaults')}</span></td></tr>`;
          }).join('')}
        </tbody></table></div>` : ''}
        ${wm.selection_note ? `<div class="bt-note" style="margin-top:8px">${esc(wm.selection_note)}</div>` : ''}`;
    }

    if (tab === 'sensitivity') {
      const p = ph.sensitivity || {}, det = p.detail || {}, mt = det.multiple_testing || {}, pp = det.price_path || {};
      return `${(p.metrics && p.metrics.coverage_note) ? `<div class="bt-banner warn">${esc(p.metrics.coverage_note)}</div>` : ''}
        ${checksTable(p.checks)}
        ${(mt.dsr || (pp && pp.n_paths > 0)) ? `<div class="bt-tiles" style="margin-top:12px">
          ${mt.dsr ? `<div class="bt-tile"><div class="l">Deflated Sharpe (DSR)</div><div class="v">${num(mt.dsr.dsr, 4)}</div></div>
          <div class="bt-tile"><div class="l">Trials Counted</div><div class="v">${esc(mt.dsr.n_trials)}</div></div>
          <div class="bt-tile"><div class="l">CSCV PBO</div><div class="v">${mt.pbo && mt.pbo.pbo != null ? num(mt.pbo.pbo, 4) : '–'}</div></div>` : ''}
          ${(pp && !pp.skipped && pp.n_paths > 0) ? `<div class="bt-tile"><div class="l">Beats Price-Path Nulls</div><div class="v ${pp.real_percentile >= 0.7 ? 'pos' : ''}">${num(pp.real_percentile * 100, 1)}% (${pp.n_paths}w)</div></div>
          <div class="bt-tile"><div class="l">Real vs Synth Med Exp</div><div class="v">${sgn(pp.real_expectancy_r, 3, 'R')} vs ${num(pp.synth_median_r, 3)}R</div></div>` : ''}
        </div>` : ''}
        ${(det.params || []).length ? `<div class="bt-scroll" style="margin-top:12px"><table class="bt-t"><thead><tr><th>Parameter</th><th class="r">Base</th><th>Shape</th><th>Neighbours</th></tr></thead><tbody>
          ${det.params.map(r => `<tr><td>${esc(r.param)}</td><td class="r">${esc(r.base)}</td><td><span class="bt-cls ${esc((r.class || '').toLowerCase())}">${esc(r.class)}</span></td><td>${(r.neighbours || []).map(n => `${n.step > 0 ? '+' : ''}${esc(n.step)}: ${n.expectancy_r == null ? '–' : sgn(n.expectancy_r, 2)}`).join(' · ')}</td></tr>`).join('')}
        </tbody></table></div>` : ''}
        ${det.heatmap && det.heatmap.ok ? sensHeatmap(det.heatmap) : ''}`;
    }

    // logs & config
    const prov = j.provenance || (rep && rep.metadata) || {};
    const sk = ((ph.backtest || {}).detail || {}).skipped || {};
    return `<div class="bt-card">
        <div class="bt-card-head"><span class="bt-card-title">Provenance &amp; Data Quality</span></div>
        <div class="bt-note">Code Hash: <code>${esc(prov.code_hash || '–')}</code> · Data Hash: <code>${esc(prov.data_hash || '–')}</code> · Friction: <code>${esc(prov.friction_profile || 'zero')}</code> · Live Parity: <b>${esc(prov.live_parity)}</b></div>
        <div class="bt-note">Filtered Signals: ${Object.entries(sk).filter(([, v]) => v).map(([k, v]) => `${esc(k)}: ${esc(v)}`).join(' · ') || 'none'}</div>
      </div>
      <div class="bt-card" style="margin-top:12px">
        <div class="bt-card-head"><span class="bt-card-title">Runner Log</span></div>
        <div class="bt-log" style="max-height:300px">${(j.log || []).map(l => `<div class="${esc(l.level)}">${esc((l.t || '').slice(11, 19))} ${esc(l.msg)}</div>`).join('') || '<div>No log entries.</div>'}</div>
      </div>`;
  }

  function renderDetailPage() {
    const wrap = st.root && st.root.querySelector('#bt-detail-wrap');
    const j = st.job;
    if (!wrap || !j) return;
    const ph = j.phases || {};
    const vcls = j.verdict === 'ROBUST' ? 'ok' : (['NEGATIVE', 'ERROR', 'NO_DATA', 'LOOKAHEAD_DETECTED'].includes(j.verdict) || (j.verdict || '').startsWith('FAILED')) ? 'bad' : 'mid';
    const steps = PH.map(([k, label], i) => {
      const p = ph[k] || { status: 'pending', progress: 0 };
      const w = Math.round((['pass', 'fail', 'inconclusive'].includes(p.status) ? 1 : (p.progress || 0)) * 100);
      return `<div class="bt-step ${esc(p.status)}"><div class="n">Phase ${i}</div><div class="t"><span>${esc(label)}</span>${pill(p.status)}</div><div class="bt-bar sm"><i style="width:${w}%"></i></div></div>`;
    }).join('');
    const tabs = REPORT_TABS.map(([k, lbl]) => `<button type="button" class="bt-tab ${st.tab === k ? 'active' : ''}" data-tab="${k}">${esc(lbl)}</button>`).join('');
    const done = TERMINAL.includes(j.status);

    wrap.innerHTML = `<div class="panel bt-report-page">
      <div class="bt-report-topbar">
        <div class="bt-report-left">
          <button type="button" class="bt-btn ghost" id="bt-back-hub">← Back to Backtests</button>
          <div>
            <div class="bt-title">${esc(j.strategy_name)} ${pill(j.status, j.verdict || j.status)}</div>
            <div class="bt-sub">${esc(j.symbol)} · ${esc(j.days)}d · <code>${esc(j.job_id)}</code></div>
          </div>
        </div>
        <div class="bt-report-actions">
          ${isRunning(j) ? '<button type="button" class="bt-btn danger" id="bt-cancel">Cancel Run</button>' : ''}
          ${done ? `<a class="bt-btn ghost" target="_blank" rel="noopener" href="${base()}/api/backtests/${encodeURIComponent(j.job_id)}/export?format=html&inline=1">Open New Tab ↗</a>
            <a class="bt-btn ghost" href="${base()}/api/backtests/${encodeURIComponent(j.job_id)}/export?format=html" download>⬇ Tear Sheet</a>
            <a class="bt-btn ghost" href="${base()}/api/backtests/${encodeURIComponent(j.job_id)}/export?format=md" download>⬇ Markdown</a>
            <a class="bt-btn ghost" href="${base()}/api/backtests/${encodeURIComponent(j.job_id)}/export?format=json" download>⬇ JSON</a>
            <a class="bt-btn ghost" href="${base()}/api/backtests/${encodeURIComponent(j.job_id)}/export?format=csv" download>⬇ CSV</a>` : ''}
          ${j.verdict === 'ROBUST' ? '<button type="button" class="bt-btn" id="bt-promote">➕ Promote</button>' : ''}
          ${!isRunning(j) ? '<button type="button" class="bt-btn danger ghost" id="bt-delete-detail">🗑 Delete</button>' : ''}
        </div>
      </div>

      <div class="panel-body">
        ${j.verdict ? `<div class="bt-verdict ${vcls}" style="margin-bottom:12px"><b>${esc(j.verdict)}</b>${(j.summary && j.summary.validation_level === 'portfolio_partial') ? ' <span class="bt-pill inconclusive" style="margin-left:6px">validation_level: portfolio_partial</span>' : ''}<span>${esc(j.verdict_detail || '')}</span></div>` : ''}
        ${j.verdict === 'PORTFOLIO_PARTIAL' ? '<div class="bt-banner warn" style="margin-bottom:12px">Portfolio partial validation: holdout, trial registry/DSR/PBO, price-path null, and scorecard were not run, and individual legs have not all passed full validation.</div>' : ''}
        ${j.error && j.status === 'failed' ? `<div class="bt-banner err" style="margin-bottom:12px">${esc(String(j.error).slice(0, 400))}</div>` : ''}
        <div class="bt-steps">${steps}</div>
        <div class="bt-tabs-bar">${tabs}</div>
        <div class="bt-tab-panel">${renderReportTab(j)}</div>
      </div>
    </div>`;

    wrap.querySelector('#bt-back-hub').onclick = () => { st.view = 'hub'; stop(); render(); };
    wrap.querySelectorAll('.bt-tab').forEach(b => b.onclick = () => { st.tab = b.dataset.tab; renderDetailPage(); });
    const cBtn = wrap.querySelector('#bt-cancel'); if (cBtn) cBtn.onclick = cancel;
    const pBtn = wrap.querySelector('#bt-promote'); if (pBtn) pBtn.onclick = promoteSymbol;
    const aBtn = wrap.querySelector('#bt-accept-council'); if (aBtn) aBtn.onclick = acceptCouncilSuggestions;
    const dBtn = wrap.querySelector('#bt-delete-detail'); if (dBtn) dBtn.onclick = () => deleteJob(j.job_id, true);
    const readMcInputs = () => {
      st.mcCfg = {
        sims: Math.max(200, Math.min(10000, parseInt(wrap.querySelector('#bt-mc-sims')?.value, 10) || 2000)),
        riskPct: Math.max(0.1, Math.min(10.0, Number(wrap.querySelector('#bt-mc-risk')?.value) || 1.0)),
        ruinPct: Math.max(1.0, Math.min(80.0, Number(wrap.querySelector('#bt-mc-ruin')?.value) || 10.0)),
        mode: wrap.querySelector('#bt-mc-mode')?.value || 'block',
        spaghetti: !!wrap.querySelector('#bt-mc-spaghetti')?.checked,
      };
    };
    const mcRunBtn = wrap.querySelector('#bt-mc-run');
    if (mcRunBtn) mcRunBtn.onclick = () => {
      readMcInputs();
      const tradesR = (st.report && Array.isArray(st.report.equity_curve)) ? st.report.equity_curve.map(t => Number(t.net_r || 0)) : [];
      st.mcCustom = simulateMcClient(tradesR, st.mcCfg);
      st.mcJobId = j.job_id;
      renderDetailPage();
    };
    const mcResetBtn = wrap.querySelector('#bt-mc-reset');
    if (mcResetBtn) mcResetBtn.onclick = () => { st.mcCustom = null; st.mcJobId = j.job_id; renderDetailPage(); };
    const mcSpChk = wrap.querySelector('#bt-mc-spaghetti');
    if (mcSpChk) mcSpChk.onchange = () => { readMcInputs(); renderDetailPage(); };
    wrap.querySelectorAll('[data-eq-unit]').forEach(btn => {
      btn.onclick = () => {
        st.eqUnit = btn.dataset.eqUnit || 'usd';
        renderDetailPage();
      };
    });
    if (global.CraveSelect && typeof global.CraveSelect.enhanceAll === 'function') {
      global.CraveSelect.enhanceAll(wrap);
    }
    const curRep = (st.report && st.reportId === j.job_id) ? st.report : null;
    renderActiveCharts(j, curRep);
  }

  function renderRunningBanner() {
    const el = st.root && st.root.querySelector('#bt-running-banner');
    if (!el) return;
    const active = (st.jobs || []).find(isRunning);
    if (!active) { el.innerHTML = ''; return; }
    el.innerHTML = `<div class="panel bt-live-strip"><div class="panel-body" style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap">
      <div><b>Running:</b> ${esc(active.strategy_name)} · ${esc(active.symbol)} ${pill(active.status)}</div>
      <div style="display:flex;gap:8px">
        <button type="button" class="bt-btn sm" id="bt-inspect-live">Inspect Live →</button>
        <button type="button" class="bt-btn sm danger" id="bt-cancel-live">Cancel</button>
      </div>
    </div></div>`;
    el.querySelector('#bt-inspect-live').onclick = () => open(active.job_id);
    el.querySelector('#bt-cancel-live').onclick = async () => { await api('/api/backtests/' + encodeURIComponent(active.job_id) + '/cancel', { method: 'POST' }); loadHistory(); };
  }

  function renderHistoryOnly() {
    const h = st.root && st.root.querySelector('#bt-history');
    const cnt = st.root && st.root.querySelector('#bt-hist-count');
    if (!h) return;
    const list = filteredSortedJobs();
    if (cnt) cnt.textContent = `Showing ${list.length} of ${(st.jobs || []).length} run(s) · Click a row to open its dedicated report page`;
    const rows = list.map(j => {
      const s = j.summary || {}, running = isRunning(j);
      return `<tr class="clk" data-id="${esc(j.job_id)}">
        <td>${when(j.created_at)}</td>
        <td><b>${esc(j.strategy_name)}</b></td>
        <td>${esc(j.symbol)}</td>
        <td>${esc(s.period_first || '')}${s.period_first ? ' → ' + esc(s.period_last) : esc(j.days + 'd')}</td>
        <td class="r">${esc(s.trades != null ? s.trades : '–')}</td>
        <td class="r">${sgn(s.return_pct, 2, '%')}</td>
        <td class="r">${num(s.max_dd_pct, 2)}%</td>
        <td class="r">${num(s.profit_factor, 2)}</td>
        <td class="r">${num(s.sharpe, 2)}</td>
        <td>${pill(j.status, j.verdict || j.status)}${s.validation_level === 'portfolio_partial' ? ' <span class="bt-note">(partial)</span>' : ''}${s.robustness_score != null ? ` <span class="bt-note"><b>${num(s.robustness_score, 0)}/100</b></span>` : ''}</td>
        <td class="r bt-row-actions">
          <button type="button" class="bt-icon-btn open-btn" data-id="${esc(j.job_id)}" title="Open report page">View</button>
          ${!running ? `<a class="bt-icon-btn" target="_blank" rel="noopener" href="${base()}/api/backtests/${encodeURIComponent(j.job_id)}/export?format=html&inline=1" title="Open Tear Sheet in new tab">↗</a>` : ''}
          ${!running ? `<button type="button" class="bt-icon-btn del del-btn" data-id="${esc(j.job_id)}" title="Delete backtest">🗑</button>` : ''}
        </td>
      </tr>`;
    }).join('');
    h.innerHTML = `<table class="bt-t"><thead><tr><th>Started</th><th>Strategy</th><th>Symbol</th><th>Period</th><th class="r">Trades</th><th class="r">Return</th><th class="r">Max DD</th><th class="r">PF</th><th class="r">Sharpe</th><th>Verdict</th><th class="r">Actions</th></tr></thead><tbody>${rows || '<tr><td colspan="11" class="bt-note" style="padding:18px;text-align:center">No matching backtests.</td></tr>'}</tbody></table>`;

    h.querySelectorAll('tr.clk').forEach(r => r.onclick = e => {
      if (e.target.closest('.bt-row-actions')) return;
      open(r.dataset.id);
    });
    h.querySelectorAll('.open-btn').forEach(b => b.onclick = e => { e.stopPropagation(); open(b.dataset.id); });
    h.querySelectorAll('.del-btn').forEach(b => b.onclick = e => { e.stopPropagation(); deleteJob(b.dataset.id, false); });
  }

  function render() {
    if (!st.mounted || !st.root) return;
    cancelAnimationFrame(st.raf);
    st.raf = requestAnimationFrame(() => {
      const b = st.root.querySelector('#bt-banner');
      if (b) b.innerHTML = st.err ? `<div class="bt-banner err">${esc(st.err)}</div>` : '';
      const hub = st.root.querySelector('#bt-hub-wrap');
      const det = st.root.querySelector('#bt-detail-wrap');
      if (!hub || !det) return;
      if (st.view === 'detail' && st.job) {
        hub.style.display = 'none';
        det.style.display = '';
        renderDetailPage();
      } else {
        det.style.display = 'none';
        hub.style.display = '';
        renderRunningBanner();
        renderHistoryOnly();
      }
    });
  }

  /* ---------- Data & Actions ---------- */
  async function loadHistory() {
    try {
      const r = await api('/api/backtests?limit=50');
      st.jobs = r.jobs || [];
      st.err = null;
    } catch (e) {
      st.err = `Backtest API unreachable (${e.message}).`;
    }
    render();
  }
  function stop() {
    if (st.es) { st.es.close(); st.es = null; }
    if (st.poll) { clearInterval(st.poll); st.poll = null; }
  }
  async function loadReport(id) {
    try {
      const rep = await api('/api/backtests/' + encodeURIComponent(id) + '/export?format=json');
      st.report = rep; st.reportId = id;
      render();
    } catch (e) { /* non-fatal */ }
  }
  function apply(snap) {
    st.job = snap;
    render();
    if (snap && TERMINAL.includes(snap.status)) {
      stop();
      loadHistory();
      if (st.reportId !== snap.job_id) loadReport(snap.job_id);
    }
  }
  async function open(id) {
    stop();
    st.view = 'detail';
    st.tab = 'overview';
    st.report = null; st.reportId = null;
    st.mcCustom = null; st.mcJobId = id;
    try {
      apply(await api('/api/backtests/' + encodeURIComponent(id)));
    } catch (e) {
      st.err = e.message; st.view = 'hub'; render(); return;
    }
    if (!isRunning(st.job)) return;
    try {
      st.es = new EventSource(base() + '/api/backtests/' + encodeURIComponent(id) + '/stream');
      st.es.addEventListener('snapshot', e => { try { apply(JSON.parse(e.data)); } catch (x) { } });
      st.es.addEventListener('end', () => { stop(); loadHistory(); });
      st.es.onerror = () => { if (st.es) { st.es.close(); st.es = null; } startPoll(id); };
    } catch (e) { startPoll(id); }
  }
  function startPoll(id) {
    if (st.poll) return;
    st.poll = setInterval(async () => { try { apply(await api('/api/backtests/' + encodeURIComponent(id))); } catch (e) { } }, 2000);
  }
  async function run() {
    const q = s => st.root.querySelector(s), btn = q('#bt-run');
    btn.disabled = true;
    try {
      const fromVal = q('#bt-from').value, toVal = q('#bt-to').value;
      const fromD = fromVal ? new Date(fromVal) : null, toD = toVal ? new Date(toVal) : new Date();
      const days = fromD ? Math.round((toD - fromD) / 86400000) : 180;
      const commissionRaw = parseFloat(q('#bt-commission').value);
      const slippageRaw = parseFloat(q('#bt-slippage').value);
      const basketRaw = (q('#bt-symbols-basket').value || '').trim();
      const symbols = basketRaw ? basketRaw.split(',').map(s => s.trim()).filter(Boolean) : null;
      const checkedStrats = st.multiMode
        ? Array.from(st.root.querySelectorAll('#bt-multi-list input[type="checkbox"]:checked')).map(c => c.value).filter(Boolean)
        : [];
      if (st.multiMode && checkedStrats.length < 2) {
        throw new Error('Select at least 2 strategies in Multi-Strategy mode (or uncheck Multi-Strategy).');
      }
      const body = {
        strategy_ref: st.multiMode ? checkedStrats[0] : q('#bt-strat').value,
        strategy_refs: st.multiMode ? checkedStrats : null,
        symbol: q('#bt-sym').value.trim() || null,
        symbols: symbols,
        days: days,
        timeframe: q('#bt-tf').value,
        data_mode: q('#bt-mode').value,
        start_date: fromVal || null,
        end_date: toVal || null,
        deposit: parseFloat(q('#bt-deposit').value) || 10000,
        leverage: parseInt(q('#bt-leverage').value) || 100,
        is_pct: parseInt(q('#bt-is-pct').value) || 70,
        friction_profile: q('#bt-friction').value || 'ecn',
        sizing_mode: q('#bt-sizing')?.value || 'additive_r',
        risk_per_trade: parseFloat(q('#bt-risk-pct')?.value || '1.0') || 1.0,
        engine_mode: q('#bt-engine-mode')?.value || 'crave',
        commission_per_lot: isNaN(commissionRaw) ? null : commissionRaw,
        slippage_frac: isNaN(slippageRaw) ? null : slippageRaw / 100,
        max_total_open: st.multiMode ? (parseInt(q('#bt-max-open')?.value) || 5) : 5,
        max_portfolio_heat_r: st.multiMode ? (parseFloat(q('#bt-max-heat')?.value) || 4.0) : 4.0,
        max_corr: st.multiMode ? (parseFloat(q('#bt-max-corr')?.value) || 0.85) : 0.85,
        mt5_trigger: q('#bt-mt5').checked,
        mt5_ea: (q('#bt-mt5-ea').value || '').trim() || null,
        mt5_terminal: (q('#bt-mt5-terminal')?.value || '').trim() || null,
        mt5_relaunch: q('#bt-mt5-relaunch') ? q('#bt-mt5-relaunch').checked : true,
        holdout_isolate: q('#bt-holdout-isolate') ? !!q('#bt-holdout-isolate').checked : true,
        wfo_plateau: !!(q('#bt-wfo-plateau') && q('#bt-wfo-plateau').checked),
        price_path_mc: q('#bt-price-path') ? !!q('#bt-price-path').checked : true,
      };
      const r = await api('/api/backtests/run', { method: 'POST', body: JSON.stringify(body) });
      st.err = null;
      await loadHistory();
      await open(r.job_id);
    } catch (e) {
      st.err = 'Could not start: ' + e.message;
      render();
    } finally {
      btn.disabled = false;
    }
  }
  async function cancel() {
    if (st.job) {
      try { await api('/api/backtests/' + encodeURIComponent(st.job.job_id) + '/cancel', { method: 'POST' }); }
      catch (e) { st.err = e.message; render(); }
    }
  }
  async function deleteJob(id, goHub) {
    if (!confirm(`Delete backtest ${id}? This permanently removes its report, trades, and trial records.`)) return;
    try {
      await api('/api/backtests/' + encodeURIComponent(id), { method: 'DELETE' });
      st.jobs = (st.jobs || []).filter(j => j.job_id !== id);
      if (goHub || (st.job && st.job.job_id === id)) {
        st.view = 'hub'; st.job = null; st.report = null; st.reportId = null; stop();
      }
      render();
    } catch (e) {
      const msg = String(e.message || '');
      st.err = msg.includes('405')
        ? 'Delete failed (HTTP 405): quant_server.py is still running an older route table in memory. Restart quant_server.py to enable Delete & Export.'
        : 'Delete failed: ' + msg;
      render();
    }
  }
  async function acceptCouncilSuggestions() {
    if (!st.job) return;
    try {
      const r = await api('/api/backtests/' + encodeURIComponent(st.job.job_id) + '/accept_suggestion', { method: 'POST', body: '{}' });
      st.err = null;
      if (r.job_id) {
        if (window._showToast) window._showToast(`Created child strategy "${r.child_strategy.name}" and queued comparison backtest ${r.job_id}.`, 'success', 6000);
        await loadHistory();
        await open(r.job_id);
      } else {
        if (window._showToast) window._showToast(`Created child strategy "${r.child_strategy.name}".`, 'success', 5000);
      }
    } catch (e) { st.err = 'Accept suggestion failed: ' + e.message; render(); }
  }
  async function promoteSymbol() {
    if (!st.job) return;
    try {
      const r = await api('/api/backtests/' + encodeURIComponent(st.job.job_id) + '/promote_symbol', {
        method: 'POST',
        body: JSON.stringify({ approve_live: true }),
      });
      st.err = null;
      const msg = r.note || (r.already_present ? 'Symbol already in strategy instruments.' : 'Promoted to Live Ready.');
      if (window._showToast) window._showToast(msg, 'success', 5000);
      render();
    } catch (e) { st.err = 'Promote failed: ' + e.message; render(); }
  }
  async function refreshCaps() {
    if (!st.mounted || !st.root) return;
    try {
      st.caps = await api('/api/backtests/capabilities');
      fillCaps();
    } catch (_) { }
  }
  async function mount(el) {
    st.root = el; st.mounted = true; st.view = 'hub';
    shell(); render();
    api('/api/backtests/mt5_status').then(applyMt5Status).catch(() => applyMt5Status(null));
    api('/api/accounts').then(r => { st.accounts = (r && r.accounts) || []; fillAccountsDropdown(); }).catch(() => {});
    try { st.caps = await api('/api/backtests/capabilities'); fillCaps(); } catch (e) { st.err = `Backtest API unreachable (${e.message}).`; render(); }
    await loadHistory();
    st.hist = setInterval(() => { if (document.visibilityState !== 'hidden' && st.view === 'hub') loadHistory(); }, 10000);
    if (!st._themeBound) {
      st._themeBound = true;
      global.addEventListener('craveThemeChanged', () => {
        if (st.mounted && st.view === 'detail' && st.job) {
          const curRep = (st.report && st.reportId === st.job.job_id) ? st.report : null;
          renderActiveCharts(st.job, curRep);
        }
      });
    }
  }
  function unmount() { st.mounted = false; destroyCharts(); stop(); clearInterval(st.hist); }
  global.BacktestPage = { mount, unmount, refreshCaps, loadHistory, _esc: esc, _state: st };
})(window);
