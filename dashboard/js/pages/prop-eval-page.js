/* Prop Firm Test Validation Lab
 * Evaluates 1 or more strategies on randomized historical sub-windows against
 * major prop firm evaluation rules (FTMO, FundedNext, The5ers, FundingPips, E8, TopStep, Apex)
 * or custom user-defined prop eval types.
 * Mount: PropEvalPage.mount(document.getElementById('prop-eval-root'))
 */
(function (global) {
  'use strict';

  const st = {
    root: null,
    profiles: [],
    caps: null,
    accounts: [],
    jobs: [],
    activeJob: null,
    poll: null,
    builderOpen: false,
    editingProfileId: null,
    err: null,
    mounted: false,
  };

  const esc = s => (global.escHtml ? global.escHtml(s) : String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])));
  const base = () => {
    if (typeof global.apiBase === 'function') return global.apiBase();
    const b = (global.CRAVE_API_BASE || '').replace(/\/$/, '');
    if (b) return b;
    return location.protocol.startsWith('http') ? '' : 'http://127.0.0.1:8765';
  };
  async function api(path, opt = {}) {
    const h = { 'Content-Type': 'application/json' };
    if (global.CRAVE_API_TOKEN) h['X-CRAVE-Token'] = global.CRAVE_API_TOKEN;
    const r = await fetch(base() + path, { ...opt, headers: h });
    let j = null; try { j = await r.json(); } catch (e) {}
    if (!r.ok) throw new Error((j && (j.error || j.reason)) || ('HTTP ' + r.status));
    return j;
  }

  const num = (v, d = 1) => (v == null || isNaN(v)) ? '–' : Number(v).toFixed(d);
  const isoToday = () => new Date().toISOString().slice(0, 10);
  const isoOffset = days => { const d = new Date(); d.setDate(d.getDate() - days); return d.toISOString().slice(0, 10); };
  const ddLabel = t => ({ static_initial: 'Static Initial', eod_trailing: 'EOD Trailing', intraday_trailing: 'Intraday Trailing' }[t] || t);
  const basisLabel = b => ({ max_balance_equity: 'Max(Bal, Eq)', balance: 'Balance', equity: 'Equity', none: 'No Daily Limit' }[b] || b);

  function pillClass(verdict, status) {
    if (status === 'queued' || status === 'running') return 'running';
    if (verdict === 'PROP_READY') return 'pass';
    if (verdict === 'MARGINAL_RISK_ADJUST') return 'inconclusive';
    return 'fail';
  }

  function curvesSVG(curves, targetPct, maxDdPct) {
    if (!curves || !curves.length) return '<div class="bt-note">Run a validation to see simulated account paths.</div>';
    const W = 680, H = 200, PL = 48, PR = 14, PT = 14, PB = 20;
    const target = 100 + Number(targetPct || 10);
    const floor = 100 - Number(maxDdPct || 10);
    let mn = floor - 1, mx = target + 1;
    curves.forEach(c => (c.curve_pct || []).forEach(v => { if (v < mn) mn = v; if (v > mx) mx = v; }));
    const X = (i, n) => PL + (W - PL - PR) * i / Math.max(1, n - 1);
    const Y = v => H - PB - (H - PT - PB) * (v - mn) / Math.max(0.01, mx - mn);
    const lines = curves.map(c => {
      const arr = c.curve_pct || [];
      if (arr.length < 2) return '';
      const pts = arr.map((v, i) => `${X(i, arr.length).toFixed(1)},${Y(v).toFixed(1)}`).join(' ');
      const col = c.status === 'funded' ? 'rgba(16,185,129,0.75)' : c.status === 'busted' ? 'rgba(239,68,68,0.60)' : 'rgba(245,158,11,0.55)';
      return `<polyline fill="none" stroke="${col}" stroke-width="${c.status === 'funded' ? '1.8' : '1.4'}" points="${pts}"/>`;
    }).join('');
    return `<svg viewBox="0 0 ${W} ${H}" width="100%" height="200" preserveAspectRatio="none">
      <line x1="${PL}" x2="${W - PR}" y1="${Y(target).toFixed(1)}" y2="${Y(target).toFixed(1)}" stroke="rgba(16,185,129,0.5)" stroke-dasharray="4 4"/>
      <line x1="${PL}" x2="${W - PR}" y1="${Y(100).toFixed(1)}" y2="${Y(100).toFixed(1)}" stroke="var(--border-strong)" stroke-dasharray="2 3"/>
      <line x1="${PL}" x2="${W - PR}" y1="${Y(floor).toFixed(1)}" y2="${Y(floor).toFixed(1)}" stroke="rgba(239,68,68,0.5)" stroke-dasharray="4 4"/>
      ${lines}
      <text x="${PL - 6}" y="${(Y(target) + 3).toFixed(1)}" text-anchor="end" font-size="10" fill="#34d399">+${num(targetPct, 0)}%</text>
      <text x="${PL - 6}" y="${(Y(100) + 3).toFixed(1)}" text-anchor="end" font-size="10" fill="var(--text-muted)">0%</text>
      <text x="${PL - 6}" y="${(Y(floor) + 3).toFixed(1)}" text-anchor="end" font-size="10" fill="#f87171">-${num(maxDdPct, 0)}%</text>
    </svg><div class="bt-note">Sample Randomized Evaluation Paths · Green: Funded · Red: Breached DD Limit · Dashed lines: Phase 1 Target &amp; Max DD</div>`;
  }

  function histSVG(hist) {
    if (!hist || !hist.counts || !hist.counts.length) return '<div class="bt-note">No funded accounts in this sample to plot completion time.</div>';
    const W = 520, H = 155, PL = 36, PR = 12, PT = 14, PB = 26;
    const mx = Math.max(1, ...hist.counts);
    const bw = (W - PL - PR) / hist.counts.length;
    const bars = hist.counts.map((c, i) => {
      const bh = ((H - PT - PB) * c) / mx;
      const x = PL + i * bw;
      return `<rect x="${(x + 2).toFixed(1)}" y="${(H - PB - bh).toFixed(1)}" width="${Math.max(6, bw - 4).toFixed(1)}" height="${bh.toFixed(1)}" rx="3" fill="rgba(59,130,246,0.75)"/>
        <text x="${(x + bw / 2).toFixed(1)}" y="${H - 8}" text-anchor="middle" font-size="9" fill="var(--text-muted)">${esc(hist.labels[i] || '')}</text>
        <text x="${(x + bw / 2).toFixed(1)}" y="${Math.max(10, H - PB - bh - 4).toFixed(1)}" text-anchor="middle" font-size="9" fill="#93c5fd">${c}</text>`;
    }).join('');
    return `<svg viewBox="0 0 ${W} ${H}" width="100%" height="155" preserveAspectRatio="none">${bars}</svg>
      <div class="bt-note">Calendar Days to Pass Full Challenge &amp; Get Funded</div>`;
  }

  function ruleSummaryHtml(p) {
    if (!p) return '';
    const phText = (p.phases || []).map(x => `${x.name}: +${x.target_pct}% (${x.min_days || 0}d min${x.max_days ? '/' + x.max_days + 'd max' : ''})`).join(' → ');
    const badges = [
      `<b>${esc(phText)}</b>`,
      `Max DD: <b>${p.max_dd_pct}% ${esc(ddLabel(p.drawdown_type))}</b>${p.trailing_locks_at_initial ? ' (locks @ initial)' : ''}`,
      p.daily_dd_pct != null ? `Daily DD: <b>${p.daily_dd_pct}%</b> (${esc(basisLabel(p.daily_dd_basis))})` : 'Daily DD: <b>None</b>',
      `Hedging: <b>${p.hedging_allowed ? 'Allowed' : 'No'}</b>`,
      `Weekend Hold: <b>${p.weekend_holding ? 'Yes' : 'No'}</b>`,
      `Overnight: <b>${p.overnight_holding ? 'Yes' : 'No'}</b>`,
      p.news_trade_window_min > 0 ? `News Blackout: <b>±${p.news_trade_window_min}m</b>` : 'News Trading: <b>Allowed</b>',
      p.consistency_max_day_pct ? `Consistency: <b>≤${p.consistency_max_day_pct}% best day</b>` : 'Consistency: <b>None</b>',
      p.max_positions ? `Max Pos: <b>${p.max_positions}</b>` : 'Max Pos: <b>Unlimited</b>',
      `Split: <b>${p.profit_split_pct}%</b> · Fee: <b>$${num(p.challenge_fee_usd, 0)}</b>`,
    ];
    return `<div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:8px">${badges.map(b =>
      `<span style="font-size:11px;padding:4px 8px;border-radius:6px;background:rgba(255,255,255,.04);border:1px solid var(--border)">${b}</span>`
    ).join('')}</div>${p.notes ? `<div class="bt-note" style="margin-top:6px">${esc(p.notes)}</div>` : ''}`;
  }

  function render() {
    if (!st.root) return;
    const selProfId = st.root.querySelector('#pe-profile')?.value || (st.profiles[0] && st.profiles[0].id) || 'ftmo_2step_normal';
    const curProf = st.profiles.find(p => p.id === selProfId) || st.profiles[0] || null;
    const ruleBox = st.root.querySelector('#pe-rule-summary');
    if (ruleBox) ruleBox.innerHTML = ruleSummaryHtml(curProf);
    const editBtn = st.root.querySelector('#pe-edit-profile');
    if (editBtn) editBtn.disabled = !curProf;
    const delBtn = st.root.querySelector('#pe-del-profile');
    if (delBtn) delBtn.style.display = curProf ? '' : 'none';
    const acctInp = st.root.querySelector('#pe-account-size');
    if (acctInp && curProf && !acctInp.dataset.touched) acctInp.value = curProf.account_size || 100000;

    const errBox = st.root.querySelector('#pe-banner');
    if (errBox) errBox.innerHTML = st.err ? `<div class="bt-banner err">${esc(st.err)}</div>` : '';

    renderHistory();
    renderReport();
  }

  function renderHistory() {
    const el = st.root.querySelector('#pe-history');
    if (!el) return;
    if (!st.jobs.length) {
      el.innerHTML = '<div class="bt-note" style="padding:14px">No prop validation runs yet. Select strategies &amp; a prop firm above to test randomized accounts.</div>';
      return;
    }
    el.innerHTML = `<table class="bt-t"><thead><tr>
      <th>Run</th><th>Prop Firm</th><th>Strategies</th><th>Timeline</th><th class="r">Accounts</th>
      <th class="r">Pass Rate</th><th class="r">Days→Fund</th><th class="r">Best Inst</th><th>Status</th><th></th>
    </tr></thead><tbody>${st.jobs.map(j => {
      const s = j.summary || {};
      const pr = s.funded_pass_rate_pct;
      const dtf = (s.days_to_fund && s.days_to_fund.median != null) ? `${num(s.days_to_fund.median, 0)}d` : '–';
      const active = st.activeJob && st.activeJob.job_id === j.job_id;
      return `<tr class="bt-row ${active ? 'active' : ''}" data-pe-id="${esc(j.job_id)}">
        <td class="bt-note">${esc((j.created_at || '').slice(0, 16).replace('T', ' '))}</td>
        <td><b>${esc(j.profile_name || j.profile_id)}</b></td>
        <td>${esc((j.strategy_names || j.strategy_refs || []).join(' + '))}</td>
        <td class="bt-note">${esc(j.start_date)} → ${esc(j.end_date)}</td>
        <td class="r">${esc(j.num_accounts)}</td>
        <td class="r ${pr != null && pr >= 50 ? 'pos' : pr != null && pr < 25 ? 'neg' : ''}">${pr != null ? num(pr, 1) + '%' : '–'}</td>
        <td class="r">${esc(dtf)}</td>
        <td class="r">${esc(s.most_suited_instrument || '–')}</td>
        <td><span class="bt-pill ${pillClass(j.verdict, j.status)}">${esc(j.verdict || j.status)}</span></td>
        <td class="r"><button type="button" class="bt-btn ghost sm pe-del-job" data-pe-del="${esc(j.job_id)}" title="Delete">🗑</button></td>
      </tr>`;
    }).join('')}</tbody></table>`;

    el.querySelectorAll('tr[data-pe-id]').forEach(row => {
      row.onclick = e => {
        if (e.target.closest('.pe-del-job')) return;
        openJob(row.dataset.peId);
      };
    });
    el.querySelectorAll('.pe-del-job').forEach(btn => {
      btn.onclick = async e => {
        e.stopPropagation();
        const id = btn.dataset.peDel;
        try {
          await api('/api/prop_eval/jobs/' + encodeURIComponent(id), { method: 'DELETE' });
          if (st.activeJob && st.activeJob.job_id === id) st.activeJob = null;
          await loadJobs();
        } catch (ex) { st.err = ex.message; render(); }
      };
    });
  }

  function renderReport() {
    const box = st.root.querySelector('#pe-report-wrap');
    if (!box) return;
    const j = st.activeJob;
    if (!j) { box.innerHTML = ''; return; }
    if (j.status === 'queued' || j.status === 'running') {
      const pct = Math.round((j.progress || 0) * 100);
      box.innerHTML = `<div class="panel" style="margin-top:14px"><div class="panel-body">
        <div style="display:flex;justify-content:space-between;margin-bottom:8px">
          <b>Running ${esc(j.profile_name)} (${esc(j.num_accounts)} randomized accounts)…</b>
          <span>${pct}%</span>
        </div>
        <div class="bt-bar"><i style="width:${pct}%"></i></div>
        <div class="bt-note" style="margin-top:6px">${esc(j.message || '')}</div>
      </div></div>`;
      return;
    }
    if (j.status === 'failed' || !j.report) {
      box.innerHTML = `<div class="bt-banner err" style="margin-top:14px">Prop validation failed: ${esc(j.error || 'Unknown error')}</div>`;
      return;
    }

    const r = j.report, s = r.summary || {}, eco = r.economics || {}, fb = r.failure_breakdown || {};
    const prof = r.profile || {};
    const p1Target = ((prof.phases || [])[0] || {}).target_pct || 10;
    const pRates = (r.phase_pass_rates || []).map(x => `${esc(x.phase)}: <b>${num(x.pass_rate_pct, 1)}%</b> (${esc(x.passed)}/${esc(s.accounts_tested)})`).join(' · ');

    const warns = (r.compatibility_warnings || []).map(w => `<div class="bt-banner warn" style="margin-bottom:6px">⚠ ${esc(w)}</div>`).join('');

    const instRows = (r.instrument_breakdown || []).map((row, idx) => `<tr>
      <td><b>${esc(row.symbol)}</b> ${idx === 0 ? '<span class="bt-pill pass">Most Suited</span>' : ''}</td>
      <td class="r">${esc(row.trades)}</td>
      <td class="r">${num(row.win_rate_pct, 1)}%</td>
      <td class="r">${num(row.profit_factor, 2)}</td>
      <td class="r ${row.expectancy_r >= 0 ? 'pos' : 'neg'}">${row.expectancy_r >= 0 ? '+' : ''}${num(row.expectancy_r, 3)}R</td>
      <td class="r ${row.total_r >= 0 ? 'pos' : 'neg'}">${row.total_r >= 0 ? '+' : ''}${num(row.total_r, 1)}R</td>
      <td class="r"><b>${num(row.suitability_score, 2)}</b></td>
    </tr>`).join('');

    const stratRows = (r.strategy_breakdown || []).map(row => `<tr>
      <td><b>${esc(row.strategy_name || row.strategy_ref)}</b></td>
      <td class="r">${esc(row.trades)}</td>
      <td class="r">${num(row.win_rate_pct, 1)}%</td>
      <td class="r">${num(row.profit_factor, 2)}</td>
      <td class="r ${row.expectancy_r >= 0 ? 'pos' : 'neg'}">${row.expectancy_r >= 0 ? '+' : ''}${num(row.expectancy_r, 3)}R</td>
      <td class="r ${row.total_r >= 0 ? 'pos' : 'neg'}">${row.total_r >= 0 ? '+' : ''}${num(row.total_r, 1)}R</td>
    </tr>`).join('');

    const rec = r.recommended_risk;
    const sweepRows = (r.risk_sweep || []).map(row => {
      const isBest = rec && Math.abs(rec.risk_mult - row.risk_mult) < 1e-6;
      return `<tr class="${isBest ? 'active' : ''}">
        <td><b>${num(row.risk_mult, 2)}x</b> (${num(row.effective_risk_pct, 2)}%/trade) ${isBest ? '<span class="bt-pill pass">Optimal EV</span>' : ''}</td>
        <td class="r ${row.funded_pass_rate_pct >= 50 ? 'pos' : ''}">${num(row.funded_pass_rate_pct, 1)}%</td>
        <td class="r ${row.bust_rate_pct > 45 ? 'neg' : ''}">${num(row.bust_rate_pct, 1)}%</td>
        <td class="r">${row.median_days_to_fund != null ? num(row.median_days_to_fund, 0) + 'd' : '–'}</td>
        <td class="r ${row.net_ev_per_attempt_usd >= 0 ? 'pos' : 'neg'}">${row.net_ev_per_attempt_usd >= 0 ? '+' : ''}$${num(row.net_ev_per_attempt_usd, 0)}</td>
      </tr>`;
    }).join('');

    const corrKeys = Object.keys(r.correlation_matrix || {});
    const corrTbl = corrKeys.length >= 2 ? `<div class="bt-card" style="margin-top:14px">
      <div class="bt-card-head">
        <span class="bt-card-title">Multi-Strategy Correlation &amp; Diversification</span>
        ${r.diversification ? `<span class="bt-pill ${r.diversification.dd_reduction_pct >= 0 ? 'pass' : 'inconclusive'}">MaxDD ${num(r.diversification.combined_max_dd_pct, 1)}% vs Worst Single ${num(r.diversification.worst_single_max_dd_pct, 1)}% (${r.diversification.dd_reduction_pct >= 0 ? '-' : '+'}${num(Math.abs(r.diversification.dd_reduction_pct), 1)}%)</span>` : ''}
      </div>
      <div class="bt-scroll"><table class="bt-t"><thead><tr><th>Leg</th>${corrKeys.map(k => `<th class="r">${esc(k.split('::')[0])}</th>`).join('')}</tr></thead><tbody>
        ${corrKeys.map(k1 => `<tr><td><b>${esc(k1)}</b></td>${corrKeys.map(k2 => `<td class="r">${num((r.correlation_matrix[k1] || {})[k2], 2)}</td>`).join('')}</tr>`).join('')}
      </tbody></table></div>
    </div>` : '';

    box.innerHTML = `<div class="panel" style="margin-top:14px">
      <div class="panel-header">
        <div>
          <div class="panel-title">Prop Firm Report · ${esc(prof.name || j.profile_name)} <span class="bt-pill ${r.trade_scope === 'all' || !r.trade_scope ? 'inconclusive' : 'pass'}">${esc(r.estimate_scope || 'in-sample estimate')}</span></div>
          <div class="panel-subtitle">${esc((j.strategy_names || []).join(' + '))} · ${esc((r.config && r.config.symbols || []).join(', '))} · ${esc(j.start_date)} → ${esc(j.end_date)} (${esc(r.config && r.config.timeline_trading_days)} trading days)</div>
        </div>
        <span class="bt-pill ${pillClass(r.verdict, 'completed')}">${esc(r.verdict)}</span>
      </div>
      <div class="panel-body">
        ${r.in_sample_warning ? `<div class="bt-banner warn" style="margin-bottom:8px">ℹ ${esc(r.in_sample_warning)}</div>` : ''}
        ${warns}
        <div class="bt-tiles">
          <div class="bt-tile"><div class="l">Funded Pass Rate</div><div class="v ${s.funded_pass_rate_pct >= 50 ? 'pos' : s.funded_pass_rate_pct < 25 ? 'neg' : ''}">${num(s.funded_pass_rate_pct, 1)}% <small class="bt-note">(${s.funded_count}/${s.accounts_tested})</small></div></div>
          <div class="bt-tile"><div class="l">Accounts Tested</div><div class="v">${esc(s.accounts_tested)} <small class="bt-note">(Bust ${num(s.bust_rate_pct, 1)}%)</small></div></div>
          <div class="bt-tile"><div class="l">Days to Pass Phase 1</div><div class="v">${s.days_to_pass_p1?.median != null ? num(s.days_to_pass_p1.median, 0) + 'd' : '–'} <small class="bt-note">(avg ${s.days_to_pass_p1?.mean != null ? num(s.days_to_pass_p1.mean, 0) + 'd' : '–'})</small></div></div>
          <div class="bt-tile"><div class="l">Days to Get Funded</div><div class="v pos">${s.days_to_fund?.median != null ? num(s.days_to_fund.median, 0) + 'd' : '–'} <small class="bt-note">(P25–75: ${s.days_to_fund?.p25 ?? '–'}–${s.days_to_fund?.p75 ?? '–'}d)</small></div></div>
          <div class="bt-tile"><div class="l">Trades to Pass Eval</div><div class="v">${s.trades_to_pass_eval?.median != null ? num(s.trades_to_pass_eval.median, 0) : '–'} <small class="bt-note">(avg ${s.trades_to_pass_eval?.mean != null ? num(s.trades_to_pass_eval.mean, 1) : '–'})</small></div></div>
          <div class="bt-tile"><div class="l">Approx Trades / Day</div><div class="v">${num(s.trades_per_day?.mean, 2)}</div></div>
          <div class="bt-tile"><div class="l">Most Suited Instrument</div><div class="v pos">${esc(s.most_suited_instrument || '–')}</div></div>
          <div class="bt-tile"><div class="l">Net EV / Challenge</div><div class="v ${eco.net_ev_per_attempt_usd >= 0 ? 'pos' : 'neg'}">${eco.net_ev_per_attempt_usd >= 0 ? '+' : ''}$${num(eco.net_ev_per_attempt_usd, 0)} <small class="bt-note">(1st payout $${num(eco.first_payout_usd, 0)})</small></div></div>
        </div>
        <div class="bt-note" style="margin-top:8px">Phase Progression: ${pRates}${s.wrapped_accounts ? ` · Wrapped regime continuations: ${s.wrapped_accounts}` : ''}${s.consistency_delays ? ` · Consistency rule extensions: ${s.consistency_delays}` : ''}${eco.attempts_per_funded ? ` · Avg attempts to get funded: <b>${num(eco.attempts_per_funded, 2)}x</b> (Avg fee $${num(eco.avg_fee_per_funded_usd, 0)})` : ''}</div>

        <div class="bt-config-cards" style="margin-top:14px">
          <div class="bt-card"><div class="bt-card-head"><span class="bt-card-title">Randomized Evaluation Equity Paths</span></div>${curvesSVG((r.charts || {}).sample_curves, p1Target, prof.max_dd_pct)}</div>
          <div class="bt-card"><div class="bt-card-head"><span class="bt-card-title">Time to Get Funded Distribution</span></div>${histSVG((r.charts || {}).days_to_fund_hist)}</div>
        </div>

        <div class="bt-card" style="margin-top:14px">
          <div class="bt-card-head"><span class="bt-card-title">Failure &amp; Rule Constraint Breakdown</span></div>
          <div class="bt-tiles">
            <div class="bt-tile"><div class="l">Daily DD Breaches</div><div class="v neg">${esc(fb.daily_dd || 0)}</div></div>
            <div class="bt-tile"><div class="l">Max / Trailing DD Breaches</div><div class="v neg">${esc(fb.max_dd || 0)}</div></div>
            <div class="bt-tile"><div class="l">Timeouts (&gt;365d)</div><div class="v">${esc(fb.timeout || 0)}</div></div>
            <div class="bt-tile"><div class="l">Hedging Blocked</div><div class="v">${esc(fb.hedging_blocked || 0)}</div></div>
            <div class="bt-tile"><div class="l">News Window Blocked</div><div class="v">${esc(fb.news_blocked || 0)}</div></div>
            <div class="bt-tile"><div class="l">Portfolio Heat / Corr Skips</div><div class="v">${esc(((fb.skipped_portfolio || {}).portfolio_heat || 0) + ((fb.skipped_portfolio || {}).correlation || 0) + ((fb.skipped_portfolio || {}).max_total_open || 0))}</div></div>
          </div>
        </div>

        ${sweepRows ? `<div class="bt-card" style="margin-top:14px">
          <div class="bt-card-head"><span class="bt-card-title">Risk Scaling Optimization (Prop Survival vs Speed)</span>${rec ? `<span class="bt-pill pass">Recommended: ${num(rec.effective_risk_pct, 2)}%/trade (${num(rec.funded_pass_rate_pct, 1)}% Pass)</span>` : ''}</div>
          <div class="bt-scroll"><table class="bt-t"><thead><tr><th>Risk Multiplier</th><th class="r">Funded Pass %</th><th class="r">Bust %</th><th class="r">Median Days</th><th class="r">Net EV / Attempt</th></tr></thead><tbody>${sweepRows}</tbody></table></div>
        </div>` : ''}

        <div class="bt-config-cards" style="margin-top:14px">
          <div class="bt-card"><div class="bt-card-head"><span class="bt-card-title">Instrument Suitability Ranking</span></div><div class="bt-scroll"><table class="bt-t"><thead><tr><th>Symbol</th><th class="r">Trades</th><th class="r">WR</th><th class="r">PF</th><th class="r">Exp R</th><th class="r">Net R</th><th class="r">Score</th></tr></thead><tbody>${instRows}</tbody></table></div></div>
          <div class="bt-card"><div class="bt-card-head"><span class="bt-card-title">Strategy Attribution</span></div><div class="bt-scroll"><table class="bt-t"><thead><tr><th>Strategy</th><th class="r">Trades</th><th class="r">WR</th><th class="r">PF</th><th class="r">Exp R</th><th class="r">Net R</th></tr></thead><tbody>${stratRows}</tbody></table></div></div>
        </div>
        ${corrTbl}
        ${r.simulation_comparison ? `<div class="bt-card" style="margin-top:14px">
          <div class="bt-card-head"><span class="bt-card-title">Simulation Stress Comparison (Block-Bootstrap MC vs Exact Historical Windows)</span><span class="bt-note">Active mode: <b>${esc(r.config?.sim_mode || 'mc_bootstrap')}</b></span></div>
          <div class="bt-scroll"><table class="bt-t"><thead><tr><th>Mode</th><th class="r">Funded Pass %</th><th class="r">Bust %</th><th class="r">Median Days</th><th class="r">Net EV / Attempt</th></tr></thead><tbody>
            ${Object.entries(r.simulation_comparison).map(([mk, mv]) => `<tr><td><b>${mk === 'mc_bootstrap' ? '5-Day Block Bootstrap + Stress (Realistic)' : 'Exact Historical Sliding Windows'}</b></td><td class="r">${num(mv.pass_rate_pct, 1)}%</td><td class="r">${num(mv.bust_rate_pct, 1)}%</td><td class="r">${mv.median_days_to_fund != null ? num(mv.median_days_to_fund, 0) + 'd' : '–'}</td><td class="r ${mv.net_ev_usd >= 0 ? 'pos' : 'neg'}">${mv.net_ev_usd >= 0 ? '+' : ''}$${num(mv.net_ev_usd, 0)}</td></tr>`).join('')}
          </tbody></table></div>
        </div>` : ''}
        ${(r.sample_real_trades && r.sample_real_trades.length) ? `<div class="bt-card" style="margin-top:14px">
          <div class="bt-card-head"><span class="bt-card-title">Sample Real Historical Trades Verified in Simulation (${esc(r.config?.total_filtered_trades || r.sample_real_trades.length)} total filtered MT5 trades)</span></div>
          <div class="bt-scroll"><table class="bt-t"><thead><tr><th>Entry (UTC)</th><th>Exit (UTC)</th><th>Strategy</th><th>Symbol</th><th>Side</th><th class="r">Entry</th><th class="r">Exit</th><th class="r">Net R</th><th>Rule</th></tr></thead><tbody>
            ${r.sample_real_trades.map(t => `<tr><td class="bt-note">${esc(t.entry_time)}</td><td class="bt-note">${esc(t.exit_time)}</td><td>${esc(t.strategy)}</td><td><b>${esc(t.symbol)}</b></td><td>${esc(t.side)}</td><td class="r">${num(t.entry_price, 2)}</td><td class="r">${num(t.exit_price, 2)}</td><td class="r ${t.r_mult >= 0 ? 'pos' : 'neg'}">${t.r_mult >= 0 ? '+' : ''}${num(t.r_mult, 2)}R</td><td class="bt-note">${esc(t.note)}</td></tr>`).join('')}
          </tbody></table></div>
        </div>` : ''}
      </div>
    </div>`;
  }

  function shell() {
    st.root.innerHTML = `<div class="bt-root">
      <div id="pe-banner"></div>
      <div class="panel">
        <div class="panel-header">
          <div>
            <div class="panel-title">Prop Firm Validation Lab</div>
            <div class="panel-subtitle">Random-window Monte Carlo evaluation across FTMO, FundedNext, FundingPips Pro, Legion, The5ers, TopStep, Apex &amp; custom rules</div>
          </div>
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
            <button type="button" class="bt-btn ghost sm" id="pe-reset-profiles" title="Restore built-in prop firm presets">↺ Reset Presets</button>
            <button type="button" class="bt-btn ghost sm" id="pe-toggle-builder">+ Add Custom Prop Eval</button>
          </div>
        </div>
        <div class="panel-body">
          <div id="pe-builder" class="bt-card" style="display:none;margin-bottom:14px">
            <div class="bt-card-head">
              <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
                <button type="button" class="bt-btn ghost sm" id="pe-b-back">← Back</button>
                <span class="bt-card-title" id="pe-builder-title">Create Custom Prop Evaluation Type</span>
              </div>
              <span class="bt-note">Saved persistently for repeatable validation</span>
            </div>
            <div class="bt-core-grid">
              <div class="bt-field"><label>Prop Firm Name</label><input id="pe-b-firm" type="text" placeholder="e.g. Alpha Capital"></div>
              <div class="bt-field"><label>Eval Plan Name</label><input id="pe-b-name" type="text" placeholder="e.g. 2-Step Pro 100K"></div>
              <div class="bt-field"><label>Account Size ($)</label><input id="pe-b-size" type="number" value="100000" min="1000" step="1000"></div>
              <div class="bt-field"><label>Steps / Phases</label><select id="pe-b-steps"><option value="1">1-Step</option><option value="2" selected>2-Step</option><option value="3">3-Step</option></select></div>
              <div class="bt-field"><label>Phase 1 Target (%)</label><input id="pe-b-p1" type="number" value="8" step="0.5" min="1"></div>
              <div class="bt-field"><label>Phase 2 Target (%)</label><input id="pe-b-p2" type="number" value="5" step="0.5" min="1"></div>
              <div class="bt-field"><label>Max Daily DD (%)</label><input id="pe-b-ddd" type="number" value="5" step="0.5" min="0" placeholder="Blank = none"></div>
              <div class="bt-field"><label>Daily DD Basis</label><select id="pe-b-basis"><option value="max_balance_equity" selected>Max(Balance, Equity)</option><option value="balance">Balance</option><option value="equity">Equity</option><option value="none">No Daily Limit</option></select></div>
              <div class="bt-field"><label>Max Overall DD (%)</label><input id="pe-b-mdd" type="number" value="10" step="0.5" min="1"></div>
              <div class="bt-field"><label>Drawdown Type</label><select id="pe-b-ddtype"><option value="static_initial" selected>Static Initial</option><option value="eod_trailing">EOD Trailing</option><option value="intraday_trailing">Intraday Trailing</option></select></div>
              <div class="bt-field"><label>Min Trading Days / Phase</label><input id="pe-b-mindays" type="number" value="4" min="0" max="60"></div>
              <div class="bt-field"><label>Consistency Max Day (%)</label><input id="pe-b-cons" type="number" value="" placeholder="Blank = none (e.g. 40)" min="10" max="100"></div>
              <div class="bt-field"><label>News Blackout (± min)</label><input id="pe-b-news" type="number" value="2" min="0" max="120"></div>
              <div class="bt-field"><label>Max Positions</label><input id="pe-b-maxpos" type="number" value="" placeholder="Blank = unlimited" min="1" max="100"></div>
              <div class="bt-field"><label>Challenge Fee ($)</label><input id="pe-b-fee" type="number" value="500" min="0" step="10"></div>
              <div class="bt-field"><label>Profit Split (%)</label><input id="pe-b-split" type="number" value="80" min="10" max="100"></div>
            </div>
            <div style="display:flex;gap:14px;flex-wrap:wrap;margin:10px 0">
              <label class="bt-check-inline"><input id="pe-b-hedge" type="checkbox" checked> Hedging Allowed</label>
              <label class="bt-check-inline"><input id="pe-b-wknd" type="checkbox"> Weekend Holding Allowed</label>
              <label class="bt-check-inline"><input id="pe-b-ovnt" type="checkbox" checked> Overnight Holding Allowed</label>
              <label class="bt-check-inline"><input id="pe-b-sl" type="checkbox"> Stop-Loss Mandatory</label>
              <label class="bt-check-inline"><input id="pe-b-lock" type="checkbox" checked> Trailing Floor Locks @ Initial Balance</label>
            </div>
            <div class="bt-field" style="margin-bottom:8px"><label>Notes (optional)</label><input id="pe-b-notes" type="text" placeholder="e.g. FundingPips 2-Step Pro rules..."></div>
            <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
              <button type="button" class="bt-btn ghost" id="pe-b-back-bottom">← Back</button>
              <button type="button" class="bt-btn" id="pe-b-save">Save Custom Prop Profile</button>
            </div>
          </div>

          <div class="bt-config-cards">
            <div class="bt-card">
              <div class="bt-card-head">
                <span class="bt-card-title">1. Prop Firm &amp; Account Rules</span>
                <div style="display:flex;gap:6px;align-items:center">
                  <button type="button" class="bt-btn ghost sm" id="pe-edit-profile">Edit Rules</button>
                  <button type="button" class="bt-btn ghost sm" id="pe-del-profile" style="color:#f87171">Delete</button>
                </div>
              </div>
              <div class="bt-card-grid-2">
                <div class="bt-field"><label for="pe-profile">Prop Evaluation Type</label><select id="pe-profile"></select></div>
                <div class="bt-field"><label for="pe-account-size">Account Size ($)</label><input id="pe-account-size" type="number" value="100000" min="1000" step="1000"></div>
              </div>
              <div id="pe-rule-summary"></div>
            </div>

            <div class="bt-card">
              <div class="bt-card-head">
                <span class="bt-card-title">2. Strategies, Timeline &amp; Sample Size</span>
                <div style="display:flex;gap:6px;align-items:center">
                  <select id="pe-load-acct" class="bt-ctrl" style="max-width:170px"><option value="">Load Account…</option></select>
                  <button type="button" class="bt-btn ghost sm" id="pe-load-acct-btn">Apply</button>
                </div>
              </div>
              <div id="pe-strat-list" style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:10px"></div>
              <div class="bt-core-grid">
                <div class="bt-field"><label for="pe-sym">Symbols (blank = strategy default)</label><input id="pe-sym" type="text" placeholder="Auto or e.g. XAUUSD=X,EURUSD=X"></div>
                <div class="bt-field"><label for="pe-tf">Timeframe</label><select id="pe-tf"><option value="auto" selected>auto (per strategy)</option><option value="5m">5m</option><option value="15m">15m</option><option value="30m">30m</option><option value="1h">1h</option><option value="4h">4h</option><option value="1d">1d</option></select></div>
                <div class="bt-field"><label for="pe-sim-mode">Simulation Mode</label><select id="pe-sim-mode"><option value="mc_bootstrap" selected>5-Day Block Bootstrap + Stress</option><option value="historical_windows">Exact Historical Windows</option></select></div>
                <div class="bt-field"><label for="pe-trade-scope">Trade Scope</label><select id="pe-trade-scope"><option value="all" selected>Full Range (In-Sample Estimate)</option><option value="wfo_oos">WFO Out-of-Sample Only</option><option value="holdout">Frozen Holdout Only</option></select></div>
                <div class="bt-field"><label for="pe-from">From</label><input id="pe-from" type="date" value="${isoOffset(730)}" max="${isoToday()}"></div>
                <div class="bt-field"><label for="pe-to">To</label><input id="pe-to" type="date" value="${isoToday()}" max="${isoToday()}"></div>
                <div class="bt-field"><label for="pe-accounts">Random Accounts</label><input id="pe-accounts" type="number" value="100" min="10" max="1000" step="10"></div>
                <div class="bt-field"><label for="pe-risk">Risk/Trade % Override</label><input id="pe-risk" type="number" value="" placeholder="Auto (strategy %)" min="0.05" max="5" step="0.05"></div>
              </div>
              <div style="display:flex;justify-content:space-between;align-items:center;margin-top:10px;flex-wrap:wrap;gap:8px">
                <label class="bt-check-inline"><input id="pe-sweep" type="checkbox" checked> Include Risk Scaling Sweep (0.25x–1.25x) for Optimal EV</label>
                <button type="button" class="bt-btn" id="pe-run">Run Prop Firm Validation</button>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div id="pe-report-wrap"></div>

      <div class="panel" style="margin-top:14px">
        <div class="panel-header"><div class="panel-title">Prop Validation History</div><div class="panel-subtitle">Click any run to inspect pass rate, days-to-fund, failure causes &amp; instrument rankings</div></div>
        <div class="panel-body-flush bt-scroll" id="pe-history"></div>
      </div>
    </div>`;

    function closeBuilder() {
      st.builderOpen = false;
      st.editingProfileId = null;
      st.root.querySelector('#pe-builder').style.display = 'none';
    }
    function openBuilder(prof) {
      const q = s => st.root.querySelector(s);
      st.builderOpen = true;
      st.editingProfileId = prof ? prof.id : null;
      q('#pe-builder').style.display = '';
      q('#pe-builder-title').textContent = prof ? `Edit Prop Rules: ${prof.name}` : 'Create Custom Prop Evaluation Type';
      q('#pe-b-save').textContent = prof ? 'Save Rule Changes' : 'Save Custom Prop Profile';
      q('#pe-b-firm').value = prof ? (prof.firm || '') : '';
      q('#pe-b-name').value = prof ? (prof.name || '') : '';
      q('#pe-b-size').value = prof ? (prof.account_size || 100000) : 100000;
      const phs = (prof && prof.phases) || [];
      q('#pe-b-steps').value = String(Math.max(1, Math.min(3, phs.length || 2)));
      q('#pe-b-p1').value = (phs[0] && phs[0].target_pct != null) ? phs[0].target_pct : 8;
      q('#pe-b-p2').value = (phs[1] && phs[1].target_pct != null) ? phs[1].target_pct : 5;
      q('#pe-b-mindays').value = (phs[0] && phs[0].min_days != null) ? phs[0].min_days : 4;
      q('#pe-b-ddd').value = (prof && prof.daily_dd_pct != null) ? prof.daily_dd_pct : (prof ? '' : 5);
      q('#pe-b-basis').value = (prof && prof.daily_dd_basis) || 'max_balance_equity';
      q('#pe-b-mdd').value = prof ? (prof.max_dd_pct || 10) : 10;
      q('#pe-b-ddtype').value = (prof && prof.drawdown_type) || 'static_initial';
      q('#pe-b-cons').value = (prof && prof.consistency_max_day_pct != null) ? prof.consistency_max_day_pct : '';
      q('#pe-b-news').value = prof ? (prof.news_trade_window_min || 0) : 2;
      q('#pe-b-maxpos').value = (prof && prof.max_positions != null) ? prof.max_positions : '';
      q('#pe-b-fee').value = prof ? (prof.challenge_fee_usd || 0) : 500;
      q('#pe-b-split').value = prof ? (prof.profit_split_pct || 80) : 80;
      q('#pe-b-hedge').checked = prof ? !!prof.hedging_allowed : true;
      q('#pe-b-wknd').checked = prof ? !!prof.weekend_holding : false;
      q('#pe-b-ovnt').checked = prof ? !!prof.overnight_holding : true;
      q('#pe-b-sl').checked = prof ? !!prof.stop_loss_required : false;
      q('#pe-b-lock').checked = prof ? !!prof.trailing_locks_at_initial : true;
      if (q('#pe-b-notes')) q('#pe-b-notes').value = prof ? (prof.notes || '') : '';
    }
    st.root.querySelector('#pe-toggle-builder').onclick = () => {
      if (st.builderOpen && !st.editingProfileId) closeBuilder();
      else openBuilder(null);
    };
    st.root.querySelector('#pe-b-back').onclick = closeBuilder;
    if (st.root.querySelector('#pe-b-back-bottom')) st.root.querySelector('#pe-b-back-bottom').onclick = closeBuilder;
    st.root.querySelector('#pe-edit-profile').onclick = () => {
      const pid = st.root.querySelector('#pe-profile')?.value;
      const cur = st.profiles.find(p => p.id === pid);
      if (cur) openBuilder(cur);
    };
    st.root.querySelector('#pe-reset-profiles').onclick = resetAllPresets;
    st.root.querySelector('#pe-profile').onchange = () => {
      const inp = st.root.querySelector('#pe-account-size');
      if (inp) delete inp.dataset.touched;
      render();
    };
    st.root.querySelector('#pe-account-size').oninput = e => { e.target.dataset.touched = '1'; };
    st.root.querySelector('#pe-b-save').onclick = saveCustomProfile;
    st.root.querySelector('#pe-del-profile').onclick = deleteCurrentCustom;
    st.root.querySelector('#pe-run').onclick = runValidation;
    st.root.querySelector('#pe-load-acct-btn').onclick = () => {
      const aid = st.root.querySelector('#pe-load-acct')?.value;
      const acc = (st.accounts || []).find(a => String(a.id) === String(aid));
      if (!acc) return;
      const en = Array.isArray(acc.strategies_enabled) ? acc.strategies_enabled : ['all'];
      const useAll = en.includes('all');
      st.root.querySelectorAll('#pe-strat-list input[type="checkbox"]').forEach(cb => {
        cb.checked = useAll || en.includes(cb.dataset.id || cb.value);
      });
      if (acc.balance > 0) {
        const inp = st.root.querySelector('#pe-account-size');
        if (inp) { inp.value = Math.round(acc.balance); inp.dataset.touched = '1'; }
      }
    };
  }

  function fillSelectors() {
    const pSel = st.root && st.root.querySelector('#pe-profile');
    if (pSel) {
      const cur = pSel.value;
      const builtins = st.profiles.filter(p => p.builtin);
      const customs = st.profiles.filter(p => !p.builtin);
      pSel.innerHTML =
        `<optgroup label="Major Prop Firms">${builtins.map(p => `<option value="${esc(p.id)}">${esc(p.name)} (${esc(p.firm)})</option>`).join('')}</optgroup>` +
        (customs.length ? `<optgroup label="Custom Prop Profiles">${customs.map(p => `<option value="${esc(p.id)}">${esc(p.name)} (${esc(p.firm)})</option>`).join('')}</optgroup>` : '');
      if (cur && st.profiles.some(p => p.id === cur)) pSel.value = cur;
    }
    const sList = st.root && st.root.querySelector('#pe-strat-list');
    if (sList && st.caps) {
      const strats = (st.caps.strategies || []).filter(s => s.kind !== 'candidate' && s.enabled !== false && s.backtestable);
      sList.innerHTML = strats.map((s, idx) =>
        `<label class="bt-strat-chip">
          <input type="checkbox" value="${esc(s.ref)}" data-id="${esc(s.id || s.ref)}" ${idx === 0 ? 'checked' : ''}>
          <span><b>${esc(s.name)}</b> <small class="bt-note">(${esc(s.symbol || 'auto')} · ${esc(s.timeframe || '15m')})</small></span>
        </label>`
      ).join('') || '<span class="bt-note">No active backtestable strategies found.</span>';
    }
    const aSel = st.root && st.root.querySelector('#pe-load-acct');
    if (aSel) {
      aSel.innerHTML = `<option value="">Load Account…</option>` + (st.accounts || []).map(a =>
        `<option value="${esc(a.id)}">${esc(a.name || a.id)} ($${num(a.balance, 0)})</option>`
      ).join('');
    }
    render();
  }

  async function saveCustomProfile() {
    const q = s => st.root.querySelector(s);
    const steps = parseInt(q('#pe-b-steps').value) || 2;
    const p1 = parseFloat(q('#pe-b-p1').value) || 8;
    const p2 = parseFloat(q('#pe-b-p2').value) || 5;
    const minD = parseInt(q('#pe-b-mindays').value) || 0;
    const phases = [];
    for (let i = 0; i < steps; i++) {
      phases.push({ name: `Phase ${i + 1}`, target_pct: i === 0 ? p1 : p2, min_days: minD, max_days: null });
    }
    const payload = {
      id: st.editingProfileId || undefined,
      is_edit: !!st.editingProfileId,
      firm: q('#pe-b-firm').value.trim() || 'Custom Prop',
      name: q('#pe-b-name').value.trim(),
      account_size: parseFloat(q('#pe-b-size').value) || 100000,
      phases,
      daily_dd_pct: q('#pe-b-ddd').value === '' ? null : parseFloat(q('#pe-b-ddd').value),
      daily_dd_basis: q('#pe-b-basis').value,
      max_dd_pct: parseFloat(q('#pe-b-mdd').value) || 10,
      drawdown_type: q('#pe-b-ddtype').value,
      trailing_locks_at_initial: q('#pe-b-lock').checked,
      consistency_max_day_pct: q('#pe-b-cons').value === '' ? null : parseFloat(q('#pe-b-cons').value),
      news_trade_window_min: parseInt(q('#pe-b-news').value) || 0,
      max_positions: q('#pe-b-maxpos').value === '' ? null : parseInt(q('#pe-b-maxpos').value),
      challenge_fee_usd: parseFloat(q('#pe-b-fee').value) || 0,
      profit_split_pct: parseFloat(q('#pe-b-split').value) || 80,
      hedging_allowed: q('#pe-b-hedge').checked,
      weekend_holding: q('#pe-b-wknd').checked,
      overnight_holding: q('#pe-b-ovnt').checked,
      stop_loss_required: q('#pe-b-sl').checked,
      notes: q('#pe-b-notes') ? q('#pe-b-notes').value.trim() : '',
    };
    try {
      const r = await api('/api/prop_eval/profiles', { method: 'POST', body: JSON.stringify(payload) });
      st.profiles = r.profiles || st.profiles;
      st.err = null;
      st.builderOpen = false;
      st.editingProfileId = null;
      q('#pe-builder').style.display = 'none';
      fillSelectors();
      if (r.profile && r.profile.id) { q('#pe-profile').value = r.profile.id; render(); }
    } catch (e) { st.err = 'Save profile failed: ' + e.message; render(); }
  }

  async function deleteCurrentCustom() {
    const pid = st.root.querySelector('#pe-profile')?.value;
    const cur = st.profiles.find(p => p.id === pid);
    if (!pid) return;
    if (!confirm(`Delete prop evaluation rule "${cur ? cur.name : pid}"?`)) return;
    try {
      const r = await api('/api/prop_eval/profiles/' + encodeURIComponent(pid), { method: 'DELETE' });
      st.profiles = r.profiles || st.profiles;
      st.err = null;
      fillSelectors();
    } catch (e) { st.err = e.message; render(); }
  }

  async function resetAllPresets() {
    if (!confirm('Restore all built-in prop firm presets (custom profiles are kept)?')) return;
    try {
      const r = await api('/api/prop_eval/profiles/reset', { method: 'POST', body: '{}' });
      st.profiles = r.profiles || st.profiles;
      st.err = null;
      fillSelectors();
    } catch (e) { st.err = e.message; render(); }
  }

  async function runValidation() {
    const q = s => st.root.querySelector(s), btn = q('#pe-run');
    btn.disabled = true;
    try {
      const strats = Array.from(st.root.querySelectorAll('#pe-strat-list input[type="checkbox"]:checked')).map(c => c.value).filter(Boolean);
      if (!strats.length) throw new Error('Select at least 1 strategy to validate.');
      const symRaw = (q('#pe-sym').value || '').trim();
      const body = {
        profile_id: q('#pe-profile').value,
        account_size: parseFloat(q('#pe-account-size').value) || 100000,
        strategy_refs: strats,
        symbols: symRaw ? symRaw.split(',').map(s => s.trim()).filter(Boolean) : null,
        timeframe: q('#pe-tf').value || 'auto',
        start_date: q('#pe-from').value,
        end_date: q('#pe-to').value,
        num_accounts: parseInt(q('#pe-accounts').value) || 100,
        sim_mode: q('#pe-sim-mode')?.value || 'mc_bootstrap',
        trade_scope: q('#pe-trade-scope')?.value || 'all',
        risk_per_trade_pct: q('#pe-risk').value === '' ? null : parseFloat(q('#pe-risk').value),
        run_risk_sweep: q('#pe-sweep').checked,
      };
      const r = await api('/api/prop_eval/run', { method: 'POST', body: JSON.stringify(body) });
      st.err = null;
      await loadJobs();
      await openJob(r.job_id);
    } catch (e) {
      st.err = 'Could not start prop validation: ' + e.message;
      render();
    } finally { btn.disabled = false; }
  }

  async function openJob(jobId) {
    try {
      const j = await api('/api/prop_eval/jobs/' + encodeURIComponent(jobId));
      st.activeJob = j;
      render();
      if (j.status === 'queued' || j.status === 'running') {
        if (st.poll) clearInterval(st.poll);
        st.poll = setInterval(async () => {
          try {
            const up = await api('/api/prop_eval/jobs/' + encodeURIComponent(jobId));
            st.activeJob = up;
            if (up.status !== 'queued' && up.status !== 'running') {
              clearInterval(st.poll); st.poll = null;
              await loadJobs();
            } else {
              renderReport();
            }
          } catch (e) {}
        }, 1200);
      }
    } catch (e) { st.err = e.message; render(); }
  }

  async function loadJobs() {
    try {
      const r = await api('/api/prop_eval/jobs?limit=30');
      st.jobs = r.jobs || [];
      if (!st.activeJob && st.jobs.length) await openJob(st.jobs[0].job_id);
      else render();
    } catch (e) {}
  }

  async function mount(el) {
    st.root = el; st.mounted = true;
    shell();
    try {
      const [pr, caps, accts] = await Promise.all([
        api('/api/prop_eval/profiles'),
        api('/api/backtests/capabilities'),
        api('/api/accounts').catch(() => ({ accounts: [] })),
      ]);
      st.profiles = pr.profiles || [];
      st.caps = caps;
      st.accounts = accts.accounts || [];
      fillSelectors();
      await loadJobs();
    } catch (e) {
      st.err = 'Could not load Prop Validation Lab: ' + e.message;
      render();
    }
  }

  function unmount() { st.mounted = false; if (st.poll) clearInterval(st.poll); }
  global.PropEvalPage = { mount, unmount };
})(window);
