/* Backtest tab. Mount:  BacktestPage.mount(document.getElementById('bt-root'))
 * Config (optional, before mount):  window.CRAVE_API_BASE = 'http://127.0.0.1:5000';  window.CRAVE_API_TOKEN = '...'
 * No mock data: if the API is unreachable the page says so. All dynamic text is HTML-escaped. */
(function (global) {
  'use strict';
  const PH = [['data', 'Data'], ['backtest', 'Backtest'], ['monte_carlo', 'Monte Carlo'], ['wfo', 'Walk-forward'], ['sensitivity', 'Sensitivity']];
  const TERMINAL = ['completed', 'negative', 'inconclusive', 'failed', 'cancelled'];
  const st = { root: null, caps: null, mt5: null, jobs: [], job: null, es: null, poll: null, hist: null, err: null, sel: null, raf: 0, mounted: false };
  const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const base = () => {
    const b = (global.CRAVE_API_BASE || '').replace(/\/$/, '');
    if (b) return b; return location.protocol.startsWith('http') ? '' : 'http://127.0.0.1:5000';
  };
  async function api(path, opt = {}) {
    const h = { 'Content-Type': 'application/json' }; if (global.CRAVE_API_TOKEN) h['X-CRAVE-Token'] = global.CRAVE_API_TOKEN;
    const r = await fetch(base() + path, { ...opt, headers: h });
    let j = null; try { j = await r.json(); } catch (e) { }
    if (!r.ok) throw new Error((j && j.error) || ('HTTP ' + r.status)); return j;
  }
  const num = (v, d = 2) => (v == null || isNaN(v)) ? '–' : Number(v).toFixed(d);
  const sgn = (v, d = 2, suf = '') => (v == null || isNaN(v)) ? '–' : `<span class="${v > 0 ? 'pos' : v < 0 ? 'neg' : ''}">${v > 0 ? '+' : ''}${Number(v).toFixed(d)}${suf}</span>`;
  const when = iso => { if (!iso) return '–'; const d = new Date(iso); return isNaN(d) ? esc(iso) : d.toLocaleString([], { month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit' }); };
  const pill = (s, txt) => `<span class="bt-pill ${esc(s || 'pending')}">${esc(txt || s || 'pending')}</span>`;
  const isRunning = j => j && (j.status === 'running' || j.status === 'queued');

  /* ---------- static launch panel (rendered once so inputs keep focus) ---------- */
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
  function shell() {
    st.root.innerHTML = `<div class="bt-root">
      <div id="bt-banner"></div>
      <div class="panel"><div class="panel-header"><div><div class="panel-title">Run a backtest</div>
        <div class="panel-subtitle">Real MT5 ticks &amp; spread → backtest → (if profitable) Monte Carlo → walk-forward → sensitivity</div></div></div>
        <div class="panel-body"><div class="bt-launch-stack">
          <div class="bt-core-grid">
            <div class="bt-field"><label for="bt-strat">Strategy</label><select id="bt-strat"></select></div>
            <div class="bt-field"><label for="bt-sym">Symbol</label><select id="bt-sym"></select></div>
            <div class="bt-field"><label for="bt-tf">Timeframe</label><select id="bt-tf">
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
            <div class="bt-field"><label for="bt-mode">Data Mode</label><select id="bt-mode"><option value="ticks">Tick Data (real ticks — most accurate)</option><option value="m1">OHLC M1 bars (fast, shorter range)</option></select></div>
          </div>

          <div class="bt-config-cards">
            <div class="bt-card">
              <div class="bt-card-head"><span class="bt-card-title">Account &amp; Execution Costs</span><span class="bt-note">MT5-matched simulation</span></div>
              <div class="bt-card-grid-2">
                <div class="bt-field"><label for="bt-deposit">Deposit ($)</label><input id="bt-deposit" type="number" value="10000" min="100" max="10000000" step="100"></div>
                <div class="bt-field"><label for="bt-leverage">Leverage</label><select id="bt-leverage">
                  <option value="1">1:1 (no leverage)</option>
                  <option value="10">1:10</option>
                  <option value="20">1:20</option>
                  <option value="50">1:50</option>
                  <option value="100" selected>1:100</option>
                  <option value="200">1:200</option>
                  <option value="500">1:500</option>
                  <option value="1000">1:1000</option>
                </select></div>
                <div class="bt-field"><label for="bt-commission">Commission / Lot (RT, $)</label><input id="bt-commission" type="number" value="" placeholder="$0.00 (default)" min="0" max="100" step="0.5"></div>
                <div class="bt-field"><label for="bt-slippage">Slippage (% of spread)</label><input id="bt-slippage" type="number" value="" placeholder="25% (default)" min="0" max="200" step="5"></div>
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
                  <label class="bt-check-inline"><input id="bt-mt5-relaunch" type="checkbox" checked> Relaunch MT5 if already running <span class="bt-note">(required on Windows so /config applies)</span></label>
                </div>
              </div>
            </div>
          </div>

          <div class="bt-action-bar">
            <div class="bt-hint" id="bt-hint"></div>
            <button class="bt-btn" id="bt-run">Run Backtest</button>
          </div>
        </div></div></div>
      <div id="bt-active"></div>
      <div class="panel"><div class="panel-header"><div><div class="panel-title">Last 15 backtests</div>
        <div class="panel-subtitle">Click a row to inspect its phases</div></div></div><div class="panel-body-flush bt-scroll" id="bt-history"></div></div></div>`;
    st.root.querySelector('#bt-run').onclick = run;
    // IS/OOS slider live label & split bar update
    const isSlider = st.root.querySelector('#bt-is-pct');
    isSlider.oninput = () => {
      const v = parseInt(isSlider.value);
      st.root.querySelector('#bt-is-pct-label').textContent = v + '%';
      st.root.querySelector('#bt-oos-pct-label').textContent = (100 - v) + '%';
      const bar = st.root.querySelector('#bt-split-is-bar');
      if (bar) bar.style.width = v + '%';
    };
    // MT5 trigger checkbox toggle + terminal switcher
    const mt5Chk = st.root.querySelector('#bt-mt5');
    mt5Chk.onchange = () => {
      st.root.querySelector('#bt-mt5-ea-row').style.display = mt5Chk.checked ? '' : 'none';
      if (mt5Chk.checked && !st.mt5) {
        api('/api/backtests/mt5_status').then(applyMt5Status).catch(() => {});
      }
    };
    st.root.querySelector('#bt-mt5-terminal').onchange = e => fillMt5Eas(e.target.value);
    st.root.querySelector('#bt-strat').onchange = e => {
      const s = (st.caps && st.caps.strategies || []).find(x => x.ref === e.target.value);
      if (s && s.symbol) {
        const symSel = st.root.querySelector('#bt-sym');
        const allSyms = (st.caps && st.caps.all_symbols) || [];
        symSel.value = allSyms.includes(s.symbol) ? s.symbol : '';
      }
      hint();
    };
    st.root.querySelector('#bt-sym').onchange = () => hint();
    st.root.querySelector('#bt-from').onchange = () => hint();
    st.root.querySelector('#bt-to').onchange = () => hint();
  }
  function hint() {
    const s = (st.caps && st.caps.strategies || []).find(x => x.ref === st.root.querySelector('#bt-strat').value); const el = st.root.querySelector('#bt-hint'); if (!el) return;
    const c = (st.caps.cache || []).find(x => s && x.symbol === (st.root.querySelector('#bt-sym').value || s.symbol));
    el.innerHTML = (s && !s.backtestable ? `<span class="bt-bad">Not backtestable: ${esc(s.reason)}</span>` : '') +
      (c ? ` Cache: ${esc(c.days)} days (${esc(c.first)} → ${esc(c.last)}), volume = ${esc(c.volume_kind)}.` : ' No cached MT5 data for this symbol yet – it will be downloaded first.') +
      ' Needs MT5 terminal running on the bot machine.';
  }
  function fillCaps() {
    const defs = (st.caps && st.caps.defaults) || {};
    const commEl = st.root.querySelector('#bt-commission');
    const slipEl = st.root.querySelector('#bt-slippage');
    if (commEl && defs.commission_per_lot != null) {
      commEl.placeholder = `$${Number(defs.commission_per_lot).toFixed(2)} (default)`;
    }
    if (slipEl && defs.slippage_frac != null) {
      slipEl.placeholder = `${Math.round(Number(defs.slippage_frac) * 100)}% (default)`;
    }
    const sel = st.root.querySelector('#bt-strat'); const g = { registry: [], candidate: [], custom: [] };
    (st.caps.strategies || []).forEach(s => {
      if (s.kind === 'custom') g.custom.push(s);
      else if (s.kind === 'candidate') g.candidate.push(s);
      else g.registry.push(s);
    });
    const opt = s => `<option value="${esc(s.ref)}" ${s.backtestable ? '' : 'disabled'}>${esc(s.name)}${s.backtestable ? '' : ' (no adapter)'}</option>`;
    sel.innerHTML = `<optgroup label="Registered strategies">${g.registry.map(opt).join('')}</optgroup>` +
      (g.custom.length ? `<optgroup label="Uploaded Python strategies">${g.custom.map(opt).join('')}</optgroup>` : '') +
      (g.candidate.length ? `<optgroup label="Generated candidates">${g.candidate.map(opt).join('')}</optgroup>` : '');
    const first = (st.caps.strategies || []).find(s => s.backtestable);
    // Symbol dropdown — all known symbols, group by type
    const symSel = st.root.querySelector('#bt-sym');
    const allSyms = st.caps.all_symbols || [];
    const groups = { 'Forex': [], 'Gold / Silver': [], 'Crypto': [], 'Other': [] };
    allSyms.forEach(s => {
      if (/^(EUR|GBP|USD|AUD|NZD|CAD|CHF|JPY|NOK|SEK|DKK)/.test(s) && s.includes('=X')) groups['Forex'].push(s);
      else if (/XAU|XAG|GC=F|SI=F|GOLD|SILVER/.test(s)) groups['Gold / Silver'].push(s);
      else if (/BTC|ETH|SOL|XRP|ADA|USDT/.test(s)) groups['Crypto'].push(s);
      else groups['Other'].push(s);
    });
    symSel.innerHTML = `<option value="">auto (from strategy)</option>` +
      Object.entries(groups).filter(([,v]) => v.length).map(([label, syms]) =>
        `<optgroup label="${esc(label)}">${syms.map(s => `<option value="${esc(s)}">${esc(s)}</option>`).join('')}</optgroup>`
      ).join('');
    if (first) { sel.value = first.ref; const defSym = first.symbol || ''; symSel.value = allSyms.includes(defSym) ? defSym : ''; }
    hint();
  }

  /* ---------- active job ---------- */
  function equitySVG(eq) {
    if (!eq || eq.length < 2) return '<div class="bt-note">Equity curve appears when trades exist.</div>';
    const W = 520, H = 148, PL = 42, PR = 10, PT = 10, PB = 10;
    const ys = eq.map(p => p[1]), mn = Math.min(0, ...ys), mx = Math.max(0.001, ...ys);
    const X = i => PL + (W - PL - PR) * i / (eq.length - 1);
    const Y = v => H - PB - (H - PT - PB) * (v - mn) / ((mx - mn) || 1);
    const pts = eq.map((p, i) => `${X(i).toFixed(1)},${Y(p[1]).toFixed(1)}`).join(' ');
    const up = ys[ys.length - 1] >= 0;
    const fmtR = v => (v > 0 ? '+' : '') + v.toFixed(1) + 'R';
    const yTicks = [...new Set([mx, 0, mn].map(v => +v.toFixed(2)))].map(v =>
      `<line x1="${PL}" x2="${W - PR}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}" stroke="${v === 0 ? 'var(--border-strong)' : 'rgba(255,255,255,0.04)'}" ${v === 0 ? 'stroke-dasharray="3 4"' : ''}/>` +
      `<text x="${PL - 6}" y="${(Y(v) + 3.5).toFixed(1)}" text-anchor="end" font-size="10" font-family="var(--font-mono)" fill="var(--text-muted)">${fmtR(v)}</text>`
    ).join('');
    return `<svg viewBox="0 0 ${W} ${H}" width="100%" height="148" preserveAspectRatio="none">${yTicks}
      <polyline fill="none" stroke="${up ? 'var(--green)' : 'var(--red)'}" stroke-width="2" points="${pts}"/></svg><div class="bt-note">Cumulative net R (after real spread &amp; costs)</div>`;
  }
  function checksTable(cs) {
    if (!cs || !cs.length) return '';
    return `<table class="bt-t"><thead><tr><th>Check</th><th class="r">Value</th><th class="r">Needed</th><th></th></tr></thead><tbody>` +
      cs.map(c => `<tr><td>${esc(c.name)}${c.note ? ` <span class="bt-note">· ${esc(c.note)}</span>` : ''}</td><td class="r">${num(c.value, 3)}</td><td class="r">${esc(c.op)} ${esc(num(c.threshold, 3))}</td><td class="${c.ok ? 'bt-ok' : 'bt-bad'}">${c.ok ? '✓' : '✗'}</td></tr>`).join('') + `</tbody></table>`;
  }
  function mt5StatusHTML(mt5r) {
    if (!mt5r) return '';
    return mt5r.ok
      ? `<div class="bt-note bt-mt5-ok">🖥 MT5 Strategy Tester launched (${esc(mt5r.terminal_name || 'MT5')} · EA <code>${esc(mt5r.ea || 'auto')}</code> · ${esc(mt5r.symbol || '')} · PID ${esc(mt5r.pid)}${mt5r.relaunched ? ' · relaunched' : ''}) · report: <code>${esc(mt5r.report_path)}</code></div>`
      : `<div class="bt-note neg">⚠ MT5 trigger failed: ${esc(mt5r.error)}</div>`;
  }
  function phaseDetail(j, key) {
    const p = (j.phases || {})[key]; if (!p) return '';
    let h = `<div class="bt-note"><b>${esc((PH.find(x => x[0] === key) || [0, key])[1])}</b> · ${pill(p.status)} ${p.reason ? '· ' + esc(p.reason) : ''}</div>` + checksTable(p.checks);
    const m = p.metrics || {};
    if (key === 'data' && m.quality) { const q = m.quality, d = m.download || {};
      h += `<div class="bt-note">${esc(q.bars)} bars · coverage ${num(q.coverage * 100, 1)}% · volume = <b>${esc(q.volume_kind)}</b>${q.volume_kind === 'tick_count' ? ' (tick count, not traded volume)' : ''} · ticks downloaded ${esc(d.ticks_total || 0)} · from ticks ${esc(d.from_ticks || 0)} / M1 fallback ${esc(d.from_m1 || 0)} days · suspicious gaps ${esc(q.suspicious_gaps)}</div>`; }
    // backtest skipped signal detail shown inline in activeHTML — no duplicate here
    if (key === 'wfo' && p.detail && p.detail.windows) h += `<div class="bt-scroll"><table class="bt-t"><thead><tr><th>#</th><th>In-sample from</th><th>OOS</th><th class="r">IS R</th><th class="r">OOS R</th><th class="r">OOS trades</th><th class="r">OOS default-params R</th><th class="r">params changed</th></tr></thead><tbody>` +
      p.detail.windows.map(w => `<tr><td>${esc(w.window)}</td><td>${esc(w.is_start)}</td><td>${esc(w.oos_start)} → ${esc(w.oos_end)}</td><td class="r">${sgn(w.is_exp, 3)}</td><td class="r">${sgn(w.oos_exp, 3)}</td><td class="r">${esc(w.oos_trades)}</td><td class="r">${sgn(w.oos_default_exp, 3)}</td><td class="r">${Object.keys(w.chosen || {}).length}</td></tr>`).join('') + `</tbody></table></div>` +
      (m.selection_note ? `<div class="bt-note">${esc(m.selection_note)}</div>` : '');
    if (key === 'sensitivity' && p.detail) {
      if (m.coverage_note) h += `<div class="bt-banner warn">${esc(m.coverage_note)}</div>`;
      h += `<div class="bt-scroll"><table class="bt-t"><thead><tr><th>Parameter</th><th class="r">Base</th><th>Shape</th><th>Neighbours (step → expectancy R)</th></tr></thead><tbody>` +
        (p.detail.params || []).map(r => `<tr><td>${esc(r.param)}${r.internal ? '' : ' <span class="bt-note">(universal)</span>'}</td><td class="r">${esc(r.base)}</td><td><span class="bt-cls ${esc(r.class)}">${esc(r.class)}</span></td><td>${(r.neighbours || []).map(n => `${n.step > 0 ? '+' : ''}${esc(n.step)}: ${n.expectancy_r == null ? '–' : sgn(n.expectancy_r, 2)}`).join(' &nbsp; ')}</td></tr>`).join('') + `</tbody></table></div>` +
        `<div class="bt-note"><b>Regimes</b> (does the plateau survive a regime change?)</div><table class="bt-t"><thead><tr><th>Regime</th><th class="r">Trades</th><th class="r">Expectancy R</th><th class="r">Neighbour median R</th><th></th></tr></thead><tbody>` +
        (p.detail.regimes || []).map(r => `<tr><td>${esc(r.regime)}</td><td class="r">${esc(r.trades)}</td><td class="r">${r.expectancy_r == null ? '–' : sgn(r.expectancy_r, 3)}</td><td class="r">${r.neighbour_median_r == null ? '–' : sgn(r.neighbour_median_r, 3)}</td><td>${!r.evaluated ? '<span class="bt-note">too few trades</span>' : r.survives ? '<span class="bt-ok">survives</span>' : '<span class="bt-bad">breaks</span>'}</td></tr>`).join('') + `</tbody></table>`;
      // 2-D Sensitivity Heatmap
      const hm = p.detail.heatmap;
      if (hm && hm.ok && hm.grid && hm.grid.length) {
        h += sensHeatmap(hm);
      }
    }
    // IS/OOS split results (backtest phase)
    if (key === 'backtest' && p.detail && p.detail.is_oos && !p.detail.is_oos.error) {
      const io = p.detail.is_oos;
      const im = io.is_metrics || {}, om = io.oos_metrics || {};
      const wfe = io.wfe != null ? io.wfe : null;
      const wfeColor = wfe == null ? '' : wfe >= 0.7 ? 'pos' : wfe >= 0.4 ? '' : 'neg';
      h += `<div class="bt-is-oos-wrap">
        <div class="bt-note"><b>IS / OOS Split</b> · ${esc(io.is_pct)}% in-sample / ${100 - io.is_pct}% out-of-sample
          ${wfe != null ? ` · WFE (OOS÷IS expectancy) <span class="${wfeColor}"><b>${num(wfe, 2)}</b></span>` : ''}
        </div>
        <table class="bt-t bt-is-oos-tbl">
          <thead><tr><th>Metric</th><th class="r">In-Sample</th><th class="r">Out-of-Sample</th></tr></thead>
          <tbody>
            <tr><td>Trades</td><td class="r">${esc(im.trades ?? '–')}</td><td class="r">${esc(om.trades ?? '–')}</td></tr>
            <tr><td>Expectancy (R)</td><td class="r">${sgn(im.expectancy_r, 3)}</td><td class="r">${sgn(om.expectancy_r, 3)}</td></tr>
            <tr><td>Profit Factor</td><td class="r">${num(im.profit_factor, 2)}</td><td class="r">${num(om.profit_factor, 2)}</td></tr>
            <tr><td>Win Rate</td><td class="r">${num(im.win_rate, 1)}%</td><td class="r">${num(om.win_rate, 1)}%</td></tr>
            <tr><td>Return %</td><td class="r">${sgn(im.return_pct, 2, '%')}</td><td class="r">${sgn(om.return_pct, 2, '%')}</td></tr>
            <tr><td>Max DD %</td><td class="r">${num(im.max_dd_pct, 2)}%</td><td class="r">${num(om.max_dd_pct, 2)}%</td></tr>
          </tbody>
        </table>
      </div>`;
      // MT5 trigger result
      h += mt5StatusHTML(p.detail.mt5_trigger);
    }
    return h;
  }
  /* ── 2-D Sensitivity Heatmap renderer ── */
  function sensHeatmap(hm) {
    const vals = hm.grid.flat().filter(v => v != null);
    if (!vals.length) return '';
    const mn = Math.min(...vals), mx = Math.max(...vals);
    const color = v => {
      if (v == null) return '#1a1a2e';
      const t = mx === mn ? 0.5 : (v - mn) / (mx - mn);
      // red(0) → yellow(0.5) → green(1)
      const r = t < 0.5 ? 255 : Math.round(255 * (1 - (t - 0.5) * 2));
      const g = t > 0.5 ? 180 : Math.round(180 * t * 2);
      return `rgb(${r},${g},40)`;
    };
    const cellW = Math.max(36, Math.min(70, Math.floor(400 / hm.labels2.length)));
    const fmt = v => v == null ? '–' : v.toFixed(2);
    let rows = hm.grid.map((row, i) => {
      const lbl = typeof hm.labels1[i] === 'number' ? (Number.isInteger(hm.labels1[i]) ? hm.labels1[i] : hm.labels1[i].toFixed(3)) : hm.labels1[i];
      const cells = row.map((v, j) => {
        const isBase = Math.abs((hm.labels1[i] - hm.baseline.p1)) < 1e-9 && Math.abs((hm.labels2[j] - hm.baseline.p2)) < 1e-9;
        return `<td style="background:${color(v)};width:${cellW}px;text-align:center;font-size:10px;padding:3px 2px;${isBase ? 'outline:2px solid #fff;font-weight:700;' : ''}">${fmt(v)}</td>`;
      }).join('');
      return `<tr><td style="font-size:10px;padding:3px 6px;white-space:nowrap;color:var(--text-muted)">${lbl}</td>${cells}</tr>`;
    }).join('');
    const headers = hm.labels2.map(v => {
      const lbl = typeof v === 'number' ? (Number.isInteger(v) ? v : v.toFixed(3)) : v;
      return `<th style="font-size:10px;width:${cellW}px;text-align:center;padding:2px">${lbl}</th>`;
    }).join('');
    return `<div class="bt-note" style="margin-top:12px"><b>Sensitivity Heatmap</b> · expectancy R · rows = <code>${esc(hm.param1)}</code> · cols = <code>${esc(hm.param2)}</code> · white border = baseline</div>
    <div style="overflow-x:auto;margin-top:6px"><table style="border-collapse:collapse">
      <thead><tr><th></th>${headers}</tr></thead>
      <tbody>${rows}</tbody>
    </table></div>
    <div style="display:flex;gap:8px;align-items:center;margin-top:4px;font-size:10px;color:var(--text-muted)">
      <span style="display:inline-block;width:60px;height:10px;background:linear-gradient(to right,rgb(255,0,40),rgb(255,180,40),rgb(0,180,40));border-radius:3px"></span>
      <span>Low → High expectancy R (min ${fmt(mn)} → max ${fmt(mx)})</span>
    </div>`;
  }
  function activeHTML() {
    const j = st.job; if (!j) return '<div class="panel"><div class="panel-body"><div class="bt-note">No job selected. Run a backtest or click one below.</div></div></div>';
    const ph = j.phases || {}, m = (ph.backtest || {}).metrics || {}, live = j.live || {};
    const cur = st.sel || j.current_phase || [...PH].reverse().map(x => x[0]).find(k => ph[k] && !['pending', 'skipped'].includes(ph[k].status)) || 'data';
    const steps = PH.map(([k, label], i) => { const p = ph[k] || { status: 'pending', progress: 0 };
      return `<div class="bt-step ${esc(p.status)} ${cur === k ? 'sel' : ''}" data-ph="${k}"><div class="n">${i === 0 ? 'Phase 0' : 'Phase ' + i}</div>
        <div class="t"><span>${esc(label)}</span>${pill(p.status)}</div><div class="bt-bar sm"><i style="width:${Math.round((p.status === 'pass' || p.status === 'fail' || p.status === 'inconclusive' ? 1 : p.progress || 0) * 100)}%"></i></div>
        <div class="m">${esc(p.status === 'running' ? (p.message || '') : p.status === 'skipped' ? 'not run' : '')}</div></div>`; }).join('');
    const vcls = j.verdict === 'ROBUST' ? 'ok' : (['NEGATIVE', 'ERROR', 'NO_DATA', 'LOOKAHEAD_DETECTED'].includes(j.verdict) || (j.verdict || '').startsWith('FAILED')) ? 'bad' : 'mid';
    const cn = j.council || {};
    const verdict = j.verdict ? `<div class="bt-verdict ${vcls}"><b>${esc(j.verdict)}</b><span>${esc(j.verdict_detail || '')}</span>${cn.status && cn.status !== 'not_needed' ? `<span class="bt-pill ${cn.status === 'received' ? 'pass' : 'pending'}">council: ${esc(cn.status)}</span>` : ''}</div>` +
      (cn.summary ? `<div class="bt-note"><b>Council:</b> ${esc(cn.summary)}</div>` : '') +
      (j.verdict === 'ROBUST' ? `<button class="bt-btn" id="bt-promote" style="margin-top:6px">➕ Add symbol to strategy</button>` : '') : '';
    const tiles = [
      ['Trades', live.trades != null ? live.trades : m.trades, 0, false],
      ['Net R', live.cum_r != null ? live.cum_r : m.total_r, 2, true],
      ['Expectancy R', m.expectancy_r, 3, true],
      ['Profit factor', m.profit_factor, 2, false],
      ['Max DD %', m.max_dd_pct, 2, false],
      ['Return %', m.return_pct, 2, true],
      ...(m.deposit != null ? [
        ['Deposit $', m.deposit, 0, false],
        ['Net P&L $', m.net_profit_usd, 2, true],
        ['Balance $', m.ending_balance_usd, 2, false]
      ] : [])
    ].map(t => `<div class="bt-tile"><div class="l">${t[0]}</div><div class="v">${t[3] ? sgn(t[1], t[2]) : num(t[1], t[2])}</div></div>`).join('');
    // Extended trade stats only when backtest has completed
    const wins = m.trades && m.win_rate != null ? Math.round(m.trades * m.win_rate / 100) : null;
    const losses = wins != null ? m.trades - wins : null;
    const riskPct = (st.caps && st.caps.defaults && st.caps.defaults.risk_per_trade) ? (st.caps.defaults.risk_per_trade * 100).toFixed(1) : '1.0';
    const extStats = m.trades ? `<div class="bt-note" style="margin-top:8px">
      <b>Trade breakdown</b> &nbsp;·&nbsp;
      Win rate <b>${num(m.win_rate, 1)}%</b> &nbsp;·&nbsp;
      <span class="pos">Wins: ${esc(wins)}</span> &nbsp;/&nbsp; <span class="neg">Losses: ${esc(losses)}</span> &nbsp;·&nbsp;
      Avg win <b>${sgn(m.avg_win_r, 2)}R</b> &nbsp;·&nbsp; Avg loss <b>${sgn(m.avg_loss_r, 2)}R</b> &nbsp;·&nbsp;
      Longest losing streak <b>${esc(m.longest_losing_streak)}</b> &nbsp;·&nbsp;
      Sharpe <b>${num(m.sharpe, 2)}</b> &nbsp;·&nbsp; T-stat <b>${num(m.t_stat, 2)}</b>
    </div>
    <div class="bt-note" style="margin-top:4px">
      <b>Costs (exchange friction)</b> &nbsp;·&nbsp;
      Avg spread cost per trade <b>${num(m.avg_cost_r, 4)}R</b> &nbsp;·&nbsp;
      Gross expectancy <b>${sgn(m.expectancy_gross_r, 3)}R</b> &nbsp;·&nbsp;
      Net expectancy <b>${sgn(m.expectancy_r, 3)}R</b> &nbsp;·&nbsp;
      Friction drag <b>${num((m.expectancy_gross_r - m.expectancy_r) / (m.expectancy_gross_r || 1) * 100, 1)}%</b> &nbsp;·&nbsp;
      Risk/trade <b>${esc(riskPct)}%</b> of capital
    </div>` : '';
    const diagSection = (ph.backtest || {}).detail ? `<div class="bt-note">Signals filtered: ${Object.entries(((ph.backtest || {}).detail || {}).skipped || {}).filter(e => e[1]).map(e => esc(e[0]) + ' ' + esc(e[1])).join(' · ') || 'none'}</div>` : '';
    const mt5Live = mt5StatusHTML(j.mt5_trigger || ((ph.backtest || {}).detail || {}).mt5_trigger);
    return `<div class="panel"><div class="panel-body"><div class="bt-head"><div><div class="bt-title">${esc(j.strategy_name)} ${pill(j.status)}</div>
      <div class="bt-sub">${esc(j.symbol)} · ${esc(j.days)}d · ${esc(j.job_id)}</div></div>
      <div class="bt-overall"><div class="bt-bar"><i style="width:${num(j.overall_progress, 0)}%"></i></div><div class="bt-note">${num(j.overall_progress, 0)}% complete${j.current_phase ? ' · ' + esc(j.current_phase.replace('_', ' ')) : ''}</div></div>
      ${isRunning(j) ? '<button class="bt-btn danger" id="bt-cancel">Cancel</button>' : ''}</div>
      <div class="bt-steps" style="margin-top:12px">${steps}</div>
      <div class="bt-tiles" style="margin-top:12px">${tiles}</div>
      ${extStats}${diagSection}${mt5Live}
      <div class="bt-two" style="margin-top:12px"><div class="bt-chart">${equitySVG(live.equity || m.equity)}</div>
        <div><div class="bt-log">${(j.log || []).slice(-8).map(l => `<div class="${esc(l.level)}">${esc((l.t || '').slice(11, 19))} ${esc(l.msg)}</div>`).join('') || '<div>waiting…</div>'}</div></div></div>
      <div style="margin-top:12px">${verdict}</div><div style="margin-top:10px">${phaseDetail(j, cur)}</div>
      ${j.error && j.status === 'failed' ? `<div class="bt-banner err" style="margin-top:10px">${esc(String(j.error).slice(0, 400))}</div>` : ''}</div></div>`;
  }
  function historyHTML() {
    const rows = st.jobs.map(j => { const s = j.summary || {}, p = j.phases || {};
      const pp = k => pill(p[k] || 'pending', (p[k] || 'pending') === 'pending' ? '·' : p[k]);
      return `<tr class="clk ${st.job && st.job.job_id === j.job_id ? 'sel' : ''}" data-id="${esc(j.job_id)}"><td>${when(j.created_at)}</td><td>${esc(j.strategy_name)}</td><td>${esc(j.symbol)}</td>
        <td>${esc(s.period_first || '')}${s.period_first ? ' → ' + esc(s.period_last) : esc(j.days + 'd')}</td><td class="r">${esc(s.trades != null ? s.trades : '–')}</td>
        <td class="r">${sgn(s.return_pct, 2, '%')}</td><td class="r">${num(s.max_dd_pct, 2)}%</td><td class="r">${num(s.profit_factor, 2)}</td><td class="r">${num(s.sharpe, 2)}</td>
        <td>${pp('backtest')}</td><td>${pp('monte_carlo')}</td><td>${pp('wfo')}</td><td>${pp('sensitivity')}</td><td>${pill(j.status, j.verdict || j.status)}</td></tr>`; }).join('');
    return `<table class="bt-t"><thead><tr><th>Started</th><th>Strategy</th><th>Symbol</th><th>Period</th><th class="r">Trades</th><th class="r">Return</th><th class="r">Max DD</th><th class="r">PF</th><th class="r">Sharpe</th><th>Backtest</th><th>MC</th><th>WFO</th><th>Sens.</th><th>Verdict</th></tr></thead><tbody>${rows || '<tr><td colspan="14" class="bt-note">No backtests yet.</td></tr>'}</tbody></table>`;
  }
  function render() {
    if (!st.mounted) return; cancelAnimationFrame(st.raf);
    st.raf = requestAnimationFrame(() => {
      const b = st.root.querySelector('#bt-banner'); if (!b) return;
      b.innerHTML = st.err ? `<div class="bt-banner err">${esc(st.err)}</div>` : '';
      const a = st.root.querySelector('#bt-active'); a.innerHTML = activeHTML();
      a.querySelectorAll('.bt-step').forEach(e => e.onclick = () => { st.sel = e.dataset.ph; render(); });
      const c = a.querySelector('#bt-cancel'); if (c) c.onclick = cancel;
      const p = a.querySelector('#bt-promote'); if (p) p.onclick = promoteSymbol;
      const h = st.root.querySelector('#bt-history'); h.innerHTML = historyHTML();
      h.querySelectorAll('tr.clk').forEach(r => r.onclick = () => { st.sel = null; open(r.dataset.id); });
    });
  }

  /* ---------- data flow ---------- */
  async function loadHistory() { try { const r = await api('/api/backtests?limit=15'); st.jobs = r.jobs || []; st.err = null; } catch (e) { st.err = `Backtest API unreachable at ${base() || location.origin} (${e.message}). Showing no data – nothing here is mocked.`; } render(); }
  function stop() { if (st.es) { st.es.close(); st.es = null; } if (st.poll) { clearInterval(st.poll); st.poll = null; } }
  function apply(snap) { st.job = snap; render(); if (snap && TERMINAL.includes(snap.status)) { stop(); loadHistory(); } }
  async function open(id) {
    stop(); try { apply(await api('/api/backtests/' + encodeURIComponent(id))); } catch (e) { st.err = e.message; render(); return; }
    if (!isRunning(st.job)) return;
    try {
      st.es = new EventSource(base() + '/api/backtests/' + encodeURIComponent(id) + '/stream');
      st.es.addEventListener('snapshot', e => { try { apply(JSON.parse(e.data)); } catch (x) { } });
      st.es.addEventListener('end', () => { stop(); loadHistory(); });
      st.es.onerror = () => { if (st.es) { st.es.close(); st.es = null; } startPoll(id); };
    } catch (e) { startPoll(id); }
  }
  function startPoll(id) { if (st.poll) return; st.poll = setInterval(async () => { try { apply(await api('/api/backtests/' + encodeURIComponent(id))); } catch (e) { } }, 2000); }
  async function run() {
    const q = s => st.root.querySelector(s), btn = q('#bt-run'); btn.disabled = true;
    try {
      const fromVal = q('#bt-from').value, toVal = q('#bt-to').value;
      const fromD = fromVal ? new Date(fromVal) : null, toD = toVal ? new Date(toVal) : new Date();
      const days = fromD ? Math.round((toD - fromD) / 86400000) : 180;
      const commissionRaw  = parseFloat(q('#bt-commission').value);
      const slippageRaw    = parseFloat(q('#bt-slippage').value);
      const mt5Trigger     = q('#bt-mt5').checked;
      const mt5Ea          = (q('#bt-mt5-ea').value || '').trim();
      const mt5Terminal    = (q('#bt-mt5-terminal')?.value || '').trim();
      const mt5Relaunch    = q('#bt-mt5-relaunch') ? q('#bt-mt5-relaunch').checked : true;
      const body = {
        strategy_ref: q('#bt-strat').value,
        symbol: q('#bt-sym').value.trim() || null,
        days: days,
        timeframe: q('#bt-tf').value,
        data_mode: q('#bt-mode').value,
        start_date: fromVal || null,
        end_date: toVal || null,
        deposit:    parseFloat(q('#bt-deposit').value) || 10000,
        leverage:   parseInt(q('#bt-leverage').value)  || 100,
        is_pct:     parseInt(q('#bt-is-pct').value)    || 70,
        commission_per_lot: isNaN(commissionRaw) ? null : commissionRaw,
        slippage_frac:      isNaN(slippageRaw)   ? null : slippageRaw / 100,
        mt5_trigger: mt5Trigger,
        mt5_ea: mt5Ea || null,
        mt5_terminal: mt5Terminal || null,
        mt5_relaunch: mt5Relaunch,
      };
      const r = await api('/api/backtests/run', { method: 'POST', body: JSON.stringify(body) });
      st.err = null; st.sel = null; await loadHistory(); await open(r.job_id);
    } catch (e) { st.err = 'Could not start: ' + e.message; render(); } finally { btn.disabled = false; }
  }
  async function cancel() { if (st.job) { try { await api('/api/backtests/' + encodeURIComponent(st.job.job_id) + '/cancel', { method: 'POST' }); } catch (e) { st.err = e.message; render(); } } }
  async function promoteSymbol() {
    if (!st.job) return;
    try {
      const r = await api('/api/backtests/' + encodeURIComponent(st.job.job_id) + '/promote_symbol', { method: 'POST' });
      st.err = null;
      alert(r.note || (r.already_present ? 'Symbol already in strategy instruments.' : 'Promotion suggestion saved. Set live_ready=True in strategy_registry.py to activate.'));
      render();
    } catch (e) { st.err = 'Promote failed: ' + e.message; render(); }
  }
  async function mount(el) {
    st.root = el; st.mounted = true; shell(); render();
    api('/api/backtests/mt5_status').then(applyMt5Status).catch(() => applyMt5Status(null));
    try { st.caps = await api('/api/backtests/capabilities'); fillCaps(); } catch (e) { st.err = `Backtest API unreachable (${e.message}).`; render(); }
    await loadHistory();
    const live = st.jobs.find(isRunning) || st.jobs[0]; if (live) open(live.job_id);
    st.hist = setInterval(() => { if (document.visibilityState !== 'hidden') loadHistory(); }, 10000);
  }
  function unmount() { st.mounted = false; stop(); clearInterval(st.hist); }
  global.BacktestPage = { mount, unmount, _esc: esc, _state: st, _classify: null };
})(window);
