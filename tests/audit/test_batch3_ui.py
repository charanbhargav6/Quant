"""Batch 3 Step 2 UI & API contract verification tests (Step 3.6 desk + Step 3.7).

Every probe executes real JS via Node.js (vm) or real Flask test_client() endpoints.
"""
from __future__ import annotations

import json
import pathlib
import re
import subprocess
from html.parser import HTMLParser
from types import SimpleNamespace

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
DASH = ROOT / "dashboard"


def _import_quant_server(monkeypatch=None):
    import pandas as pd
    import yfinance as yf

    if monkeypatch is not None:
        monkeypatch.setattr(yf, "download", lambda *a, **kw: pd.DataFrame())
    import quant_server as qs

    return qs


def _run_node(script: str) -> dict:
    proc = subprocess.run(
        ["node", "-e", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"Node exited {proc.returncode}:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [l for l in proc.stdout.strip().splitlines() if l.strip()]
    return json.loads(lines[-1])


# ── 3.7a ConnMgr casing (markets-live.js, risk-page.js) & duplicate SSE ─────


def test_3_7_markets_live_and_risk_use_ConnMgr_singleton_no_duplicate_sse():
    script = r"""
const fs = require('fs');
const vm = require('vm');
function runPage(relPath) {
  const connListeners = [];
  const esUrls = [];
  const docListeners = {};
  function makeEl() { return { innerHTML: '', textContent: '', style: {}, className: '', title: '', dataset: {}, addEventListener: () => {}, querySelectorAll: () => [], querySelector: () => null }; }
  const els = new Proxy({}, { get: (t, k) => (t[k] || (t[k] = makeEl())) });
  const ctx = {
    console: { log: () => {}, warn: () => {}, error: () => {} },
    setInterval: () => 1, clearInterval: () => {}, setTimeout: () => 1, clearTimeout: () => {},
    fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve({}) }),
    EventSource: function(url) { esUrls.push(url); this.addEventListener = () => {}; this.close = () => {}; },
    document: {
      readyState: 'complete',
      getElementById: (id) => els[id],
      querySelector: () => makeEl(),
      querySelectorAll: () => [],
      addEventListener: (ev, cb) => { (docListeners[ev] = docListeners[ev] || []).push(cb); },
    },
  };
  ctx.window = ctx;
  ctx.ConnMgr = { on: (ev, cb) => connListeners.push(ev), isMock: () => false };
  vm.runInNewContext(fs.readFileSync(relPath, 'utf8'), ctx, { filename: relPath });
  return { connListeners, esUrls };
}
const ml = runPage('dashboard/js/pages/markets-live.js');
const rp = runPage('dashboard/js/pages/risk-page.js');
console.log(JSON.stringify({ ml, rp }));
"""
    res = _run_node(script)
    assert "market" in res["ml"]["connListeners"], res["ml"]
    assert res["ml"]["esUrls"] == [], res["ml"]
    assert "risk" in res["rp"]["connListeners"], res["rp"]
    assert res["rp"]["esUrls"] == [], res["rp"]


# ── 3.7b supabase-client.js calls missing ConnMgr._onSupabaseHeartbeat ───────


def test_3_7_supabase_client_heartbeat_matches_ConnMgr_export():
    sb_src = (DASH / "js" / "data" / "supabase-client.js").read_text(encoding="utf-8")
    script = r"""
const fs = require('fs');
const vm = require('vm');
const ctx = {
  console: { log: () => {}, warn: () => {}, error: () => {} },
  setInterval: () => 1, clearInterval: () => {}, setTimeout: () => 1, clearTimeout: () => {},
  EventSource: function() { this.addEventListener = () => {}; this.close = () => {}; },
  document: { querySelectorAll: () => [], dispatchEvent: () => {}, addEventListener: () => {} },
  CustomEvent: function(n, o) { this.name = n; this.detail = o && o.detail; },
};
ctx.window = ctx;
vm.runInNewContext(fs.readFileSync('dashboard/js/connection/conn-mgr.js', 'utf8'), ctx);
console.log(JSON.stringify({ keys: Object.keys(ctx.ConnMgr || {}), hasHeartbeat: typeof (ctx.ConnMgr && ctx.ConnMgr._onSupabaseHeartbeat) === 'function' }));
"""
    res = _run_node(script)
    assert "_onSupabaseHeartbeat" in sb_src
    assert res["hasHeartbeat"] is True, f"ConnMgr exports {res['keys']} but lacks _onSupabaseHeartbeat"


# ── 3.7c data-service.js defaults DATA_MODE to 'mock' ────────────────────────


def test_3_7_data_service_defaults_to_api_not_mock():
    script = r"""
const fs = require('fs');
const vm = require('vm');
const ctx = {
  console: { log: () => {}, warn: () => {}, error: () => {} },
  ApiProvider: { name: 'api', init: () => {} },
  MockProvider: { name: 'mock', init: () => {} },
};
ctx.window = ctx;
vm.runInNewContext(fs.readFileSync('dashboard/js/data/data-service.js', 'utf8'), ctx);
ctx.DS.init();
console.log(JSON.stringify({ mode: ctx.DS._mode, provider: ctx.DS._provider && ctx.DS._provider.name }));
"""
    res = _run_node(script)
    assert res["mode"] == "api", res
    assert res["provider"] == "api", res


# ── 3.7d Account onboarding & Strategy P&L % vs $ mismatches ────────────────


def test_3_7_account_wizard_mt5_terminal_path_and_prop_demo_payload_contract(tmp_path, monkeypatch):
    import core.account_endpoints as aep
    import core.process_supervisor as ps_mod
    from core.database_manager import DatabaseManager
    qs = _import_quant_server(monkeypatch)

    # Extract submitAccountWizard payload construction from index.html
    html = (DASH / "index.html").read_text(encoding="utf-8")
    m = re.search(r"async function submitAccountWizard\(\)\s*\{(.*?)\n\}\s*\n", html, re.S)
    assert m, "submitAccountWizard not found in index.html"
    fn_src = "async function submitAccountWizard() {" + m.group(1) + "\n}"

    node_script = f"""
const sentPayloads = [];
const values = {{
  'aw-profile': 'ftmo_demo_1',
  'aw-alias': 'FTMO Demo',
  'aw-type': 'prop_firm',
  'aw-mode': 'demo',
  'aw-login': '123456',
  'aw-server': 'FTMO-Demo',
  'aw-password': 'secret',
  'aw-terminal-path': 'C:\\\\MT5Custom\\\\terminal64.exe',
  'aw-prop-firm': 'ftmo',
  'aw-account-size': '100000',
}};
const document = {{
  getElementById: (id) => id === 'aw-confirm-live'
    ? {{ checked: false, disabled: false, textContent: '' }}
    : {{ value: values[id] || '', disabled: false, textContent: '' }},
}};
const fetch = async (url, opts) => {{
  sentPayloads.push(JSON.parse(opts.body));
  return {{ ok: true, json: async () => ({{ status: 'success', account: {{ balance: 100000, server: 'FTMO-Demo', launch: {{ mode: 'isolated' }} }} }}) }};
}};
function _awStatus() {{}}
function loadAccounts() {{}}
function closeAccountWizard() {{}}
const window = {{ CRAVE_API_BASE: '', CRAVE_API_TOKEN: 'tok' }};
let _awSelectedBroker = 'mt5';
{fn_src}
submitAccountWizard().then(() => console.log(JSON.stringify({{ payloads: sentPayloads }})));
"""
    wizard_res = _run_node(node_script)
    payload = wizard_res["payloads"][0]

    db = DatabaseManager(db_path=str(tmp_path / "acct_3_7.db"))
    try:
        monkeypatch.setattr(qs, "_db", db)
        monkeypatch.setattr(qs, "get_db_agent", lambda: db)
        monkeypatch.setattr(aep, "_write_profile_env", lambda profile, vals: None)
        monkeypatch.setattr(
            aep,
            "verify_and_connect",
            lambda acc_type, broker, creds: {
                "ok": True,
                "requires_oauth": False,
                "balance": 100_000.0,
                "equity": 100_000.0,
                "currency": "USD",
                "server": creds.get("server", "FTMO-Demo"),
                "reason": None,
            },
        )
        launched = []
        monkeypatch.setattr(
            ps_mod,
            "get_supervisor",
            lambda _db: SimpleNamespace(launch=lambda aid: launched.append(aid) or {"ok": True, "port": 9101}),
        )
        monkeypatch.setenv("ACCOUNT_ENCRYPTION_KEY", __import__("cryptography.fernet", fromlist=["Fernet"]).Fernet.generate_key().decode())
        monkeypatch.setenv("MT5_TERMINAL_PATH", "C:\\DefaultMT5\\terminal64.exe")

        client = qs.app.test_client()
        resp = client.post(
            "/api/accounts/add",
            json=payload,
            headers={"Origin": "http://127.0.0.1:8765"},
        )
        body = resp.get_json()
        assert resp.status_code == 200 and body["status"] == "success", body
        assert launched, f"Isolated terminal launch skipped despite terminal path in payload: {payload} -> {body}"
    finally:
        conn = getattr(getattr(db, "_local", None), "conn", None)
        if conn is not None:
            conn.close()
            db._local.conn = None


def test_3_7_strategy_pnl_units_match_between_api_and_ui(tmp_path, monkeypatch):
    from core.database_manager import DatabaseManager
    qs = _import_quant_server(monkeypatch)

    db = DatabaseManager(db_path=str(tmp_path / "pnl_3_7.db"))
    try:
        db.save_trade({
            "trade_id": "PNL1",
            "symbol": "EURUSD=X",
            "direction": "buy",
            "entry_price": 1.10,
            "exit_price": 1.12,
            "stop_loss": 1.09,
            "lot_size": 1.0,
            "pnl_usd": 250.0,
            "pnl_pct": 2.5,
            "r_multiple": 2.0,
            "outcome": "tp",
            "grade": "A",
            "confidence": 80,
            "exchange": "mt5",
            "is_paper": False,
            "node": "strat_alpha",
            "strategy_id": "strat_alpha",
            "open_time": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).strftime("%Y-%m-%dT10:00:00+00:00"),
            "close_time": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).strftime("%Y-%m-%dT12:00:00+00:00"),
        })
        item = qs._enrich_strategy_item({"id": "strat_alpha", "name": "Alpha"}, db, {}, db_accounts=[])

        # index.html formats today_pnl and overall_pnl via fmt.currency(...) OR dedicated *_usd / pct formatter
        html = (DASH / "index.html").read_text(encoding="utf-8")
        uses_currency_on_today_pnl = "fmt.currency(s.today_pnl" in html
        if uses_currency_on_today_pnl:
            assert item["today_pnl"] == pytest.approx(250.0), f"UI renders fmt.currency(s.today_pnl) ($) but API returned {item['today_pnl']} (%)"
            assert item["overall_pnl"] == pytest.approx(250.0)
        else:
            assert "today_pnl_usd" in item or "fmt.pct(s.today_pnl" in html
    finally:
        conn = getattr(getattr(db, "_local", None), "conn", None)
        if conn is not None:
            conn.close()
            db._local.conn = None


# ── 3.7e /api/risk & /api/execution ?account= param + prop_eval int(limit) ───


def test_3_7_api_risk_and_execution_respect_account_query_param(tmp_path, monkeypatch):
    from core.database_manager import DatabaseManager
    qs = _import_quant_server(monkeypatch)

    db = DatabaseManager(db_path=str(tmp_path / "acct_scope.db"))
    try:
        db.add_account("demo", "11111", "pw", "Srv-A", 10_000.0)
        db.add_account("demo", "22222", "pw", "Srv-B", 50_000.0)
        db.save_trade({
            "trade_id": "T_A1", "symbol": "EURUSD=X", "direction": "buy",
            "entry_price": 1.1, "exit_price": 1.09, "stop_loss": 1.09,
            "lot_size": 0.1, "pnl_usd": -100.0, "pnl_pct": -1.0,
            "r_multiple": -1.0, "outcome": "sl", "grade": "B",
            "confidence": 70, "exchange": "mt5", "is_paper": False,
            "open_time": "2026-12-25T10:00:00+00:00",
            "close_time": "2026-12-25T11:00:00+00:00",
            "account_login": "11111",
        })
        fake_mt5 = SimpleNamespace(
            is_connected=lambda: True,
            get_account_info=lambda: {"login": 11111, "server": "Srv-A", "balance": 10_000.0, "equity": 9_900.0, "profit": -100.0},
            get_positions=lambda: [{"ticket": 9001, "symbol": "EURUSD=X", "direction": "buy", "volume": 0.1, "entry_price": 1.1, "profit": -100.0, "current_sl": 1.09, "current_tp": 1.12}],
            get_closed_trades=lambda days=30: [],
        )
        monkeypatch.setattr(qs, "get_db_agent", lambda: db)
        monkeypatch.setattr(qs, "get_broker_agent", lambda: fake_mt5)
        monkeypatch.setattr(qs, "check_conn", lambda: {"mt5": True, "binance": False, "alpaca": False, "zerodha": False})
        monkeypatch.setattr(qs, "get_news_events", lambda: [])
        monkeypatch.setattr(qs, "live_price", lambda m, s: 1.10)
        import interfaces.websocket_manager as ws_mod
        import risk.portfolio_risk_engine as pre_mod
        monkeypatch.setattr(ws_mod, "get_ws", lambda: SimpleNamespace(get_live_price=lambda s: None))
        monkeypatch.setattr(pre_mod.PortfolioRiskEngine, "get_full_heat", lambda self: {"total": 0.0, "by_market": {}, "by_currency": {}, "by_symbol": {}})

        client = qs.app.test_client()
        r_risk = client.get("/api/risk?account=22222").get_json()
        r_exec = client.get("/api/execution?account=22222").get_json()

        # Scoped to account 22222: should NOT leak account 11111's open positions or Srv-A balance
        acct_names = [a.get("name") for a in (r_risk.get("accounts") or [])]
        assert "Srv-A" not in acct_names, r_risk
        assert len(r_exec.get("orders") or []) == 0, r_exec
    finally:
        conn = getattr(getattr(db, "_local", None), "conn", None)
        if conn is not None:
            conn.close()
            db._local.conn = None


def test_3_7_prop_eval_jobs_invalid_limit_returns_400_not_500(monkeypatch):
    qs = _import_quant_server(monkeypatch)

    client = qs.app.test_client()
    orig_testing = client.application.config.get("TESTING", False)
    client.application.config["TESTING"] = False  # observe real HTTP status instead of uncaught raise
    try:
        resp = client.get("/api/prop_eval/jobs?limit=abc")
        assert resp.status_code == 400, f"Expected clean 400, got {resp.status_code}"
    finally:
        client.application.config["TESTING"] = orig_testing


# ── 3.7f XSS / unescaped innerHTML sinks & incomplete esc() ────────────────


def test_3_7_js_esc_and_data_service_fmt_neutralize_xss():
    script = r"""
const fs = require('fs');
const vm = require('vm');
const dsCtx = { console: { log: () => {}, warn: () => {}, error: () => {} }, ApiProvider: {}, MockProvider: {} };
dsCtx.window = dsCtx;
vm.runInNewContext(fs.readFileSync('dashboard/js/data/data-service.js', 'utf8'), dsCtx);

const payload = '<img src=x onerror="alert(1)" \'onload=x>';
const fmtOut = {
  regime: dsCtx.DS.fmt.regime(payload),
  bias: dsCtx.DS.fmt.bias(payload),
  direction: dsCtx.DS.fmt.direction(payload),
};

// Check esc() behavior extracted from page modules
const escResults = {};
for (const rel of ['dashboard/js/pages/markets-live.js', 'dashboard/js/pages/risk-page.js', 'dashboard/js/pages/options-page.js', 'dashboard/js/pages/india-markets.js']) {
  const src = fs.readFileSync(rel, 'utf8');
  const line = src.split('\n').find(l => /^\s*(?:function esc\b|(?:var|const)\s+esc\s*=)/.test(l));
  const c = {};
  vm.runInNewContext(line + '\nresult = esc(' + JSON.stringify(payload) + ');', c);
  escResults[rel] = c.result;
}
console.log(JSON.stringify({ fmtOut, escResults }));
"""
    res = _run_node(script)
    for name, html in res["fmtOut"].items():
        assert "<img" not in html and '"' not in html.split(">")[1], f"DS.fmt.{name} unescaped: {html}"
    for rel, escaped in res["escResults"].items():
        assert all(ch not in escaped for ch in ("<", ">", '"', "'")), f"{rel} esc() incomplete: {escaped}"


def test_3_7_prop_eval_page_escapes_phase_in_innerHTML():
    script = r"""
const fs = require('fs');
const vm = require('vm');
const reportBox = { innerHTML: '' };
const root = {
  innerHTML: '',
  querySelector: (sel) => sel === '#pe-report-wrap' ? reportBox : { innerHTML: '', value: '', disabled: false, style: {}, addEventListener: () => {}, querySelector: () => null, querySelectorAll: () => [] },
  querySelectorAll: () => [],
  addEventListener: () => {},
};
const ctx = {
  console: { log: () => {}, warn: () => {}, error: () => {} },
  location: { protocol: 'http:' },
  fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve({ profiles: [], strategies: [], jobs: [] }) }),
  document: { getElementById: () => root },
};
ctx.window = ctx;
vm.runInNewContext(fs.readFileSync('dashboard/js/pages/prop-eval-page.js', 'utf8'), ctx);
// Trigger renderReport with x.phase XSS payload via module-internal test hook or load active job
ctx.fetch = (url) => Promise.resolve({
  ok: true,
  json: () => Promise.resolve({
    job_id: 'pe_1',
    status: 'completed',
    report: {
      summary: { accounts_tested: 10 },
      profile: { phases: [{ target_pct: 10 }] },
      phase_pass_rates: [{ phase: '<img src=x onerror=alert(1)>', pass_rate_pct: 50, passed: 5 }],
      economics: {},
      failure_breakdown: {},
    },
  }),
});
ctx.PropEvalPage.mount(root);
"""
    # Inject a small helper to wait for promise microtasks in Node
    script_async = script + r"""
Promise.resolve().then(() => new Promise(r => setTimeout(r, 20))).then(() => {
  // If no jobs loaded initially, simulate selecting job via fetch
  return Promise.all([]);
});
"""
    # Simpler: mock initial /api/prop_eval/jobs response to contain pe_1 so mount() auto-loads and renders it!
    direct_script = r"""
const fs = require('fs');
const vm = require('vm');
const reportBox = { innerHTML: '' };
const makeDummy = () => ({ innerHTML: '', value: '', disabled: false, style: {}, addEventListener: () => {}, querySelector: () => makeDummy(), querySelectorAll: () => [] });
const root = {
  innerHTML: '',
  querySelector: (sel) => sel === '#pe-report-wrap' ? reportBox : makeDummy(),
  querySelectorAll: () => [],
  addEventListener: () => {},
};
const jobDoc = {
  job_id: 'pe_xss',
  status: 'completed',
  report: {
    summary: { accounts_tested: 10, funded_pass_rate_pct: 50, bust_rate_pct: 10, timeout_rate_pct: 40, days_to_fund: {}, trading_days_to_fund: {}, trades_per_day: {} },
    profile: { name: 'FTMO', account_size: 100000, max_dd_pct: 10, daily_dd_pct: 5, dd_type: 'static', phases: [{ name: 'P1', target_pct: 10, min_days: 5 }] },
    phase_pass_rates: [{ phase: '<img src=x onerror=alert(1)>', pass_rate_pct: 50, passed: 5 }],
    economics: {},
    failure_breakdown: {},
  },
};
const ctx = {
  console: { log: () => {}, warn: () => {}, error: () => {} },
  location: { protocol: 'http:' },
  fetch: (url) => {
    if (url.includes('/profiles')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true, profiles: [] }) });
    if (url.includes('/strategies')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ strategies: [] }) });
    if (url.includes('/jobs/pe_xss')) return Promise.resolve({ ok: true, json: () => Promise.resolve(jobDoc) });
    if (url.includes('/jobs')) return Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true, jobs: [{ job_id: 'pe_xss', status: 'completed', profile_name: 'FTMO' }] }) });
    return Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
  },
  document: { getElementById: () => root },
  setTimeout, clearTimeout,
};
ctx.window = ctx;
vm.runInNewContext(fs.readFileSync('dashboard/js/pages/prop-eval-page.js', 'utf8'), ctx);
ctx.PropEvalPage.mount(root);
setTimeout(() => { console.log(JSON.stringify({ html: reportBox.innerHTML })); }, 40);
"""
    res = _run_node(direct_script)
    assert res["html"] and "<img" not in res["html"], res["html"]


def test_3_7_backtest_page_integrates_mc_whatif_and_removes_standalone_desk():
    assert not (DASH / "robustness_desk.html").exists(), "standalone robustness_desk.html must be removed"
    bt_js = (DASH / "js" / "pages" / "backtest-page.js").read_text(encoding="utf-8")
    assert "robustness-desk" not in bt_js and "robustness_desk" not in bt_js

    clean_e2e = r"""
const fs = require('fs');
const vm = require('vm');
const makeEl = () => ({ innerHTML: '', textContent: '', value: '', checked: false, style: {}, dataset: {}, className: '', options: [], classList: { toggle: () => {} }, addEventListener: () => {}, querySelector: () => null, querySelectorAll: () => [] });
const els = new Proxy({}, { get: (t, k) => (t[k] || (t[k] = makeEl())) });
const root = makeEl();
const tabs = ['overview', 'is_oos', 'monte_carlo', 'wfo', 'sensitivity'].map(t => ({ dataset: { tab: t }, onclick: null }));
const detailEls = new Proxy({}, { get: (t, k) => (t[k] || (t[k] = makeEl())) });
const detailWrap = els['#bt-detail-wrap'];
detailWrap.querySelector = (s) => detailEls[s];
detailWrap.querySelectorAll = (s) => s === '.bt-tab' ? tabs : [];
const runBanner = makeEl();
const inspectBtn = makeEl();
runBanner.querySelector = (s) => s === '#bt-inspect-live' ? inspectBtn : makeEl();
els['#bt-running-banner'] = runBanner;
root.querySelector = (s) => els[s];
root.querySelectorAll = () => [];
const activeJob = { job_id: 'bt_test_1', strategy_name: '<img src=x onerror=alert(1)>', symbol: 'EURUSD=X', days: 180, status: 'running' };
const doneJob = {
  job_id: 'bt_test_1',
  strategy_name: '<img src=x onerror=alert(1)>',
  symbol: 'EURUSD=X',
  days: 180,
  status: 'negative',
  verdict: '<script>alert(1)</script>',
  phases: {
    data: { status: 'pass', progress: 1 },
    backtest: { status: 'fail', progress: 1, metrics: { trades: 14, return_pct: -2.0 } },
    monte_carlo: { status: 'skipped', progress: 0, metrics: {} },
    wfo: { status: 'pass', progress: 1, metrics: { wfe: 0.625, param_stability: 0.8 }, detail: { windows: [{ window: 1, is_start: '2025-01-01', oos_start: '2025-03-01', oos_end: '2025-04-01', is_exp: 0.4, oos_exp: 0.25, oos_trades: 14, oos_default_exp: 0.1, chosen: { fast: 10 } }] } },
    sensitivity: { status: 'skipped', detail: {} },
  },
};
const repPayload = {
  equity_curve: Array.from({ length: 14 }, (_, i) => ({ net_r: i % 3 === 0 ? -0.9 : 1.4, cum_r: i * 0.3 })),
};
const ctx = {
  console: { log: () => {}, warn: () => {}, error: () => {} },
  location: { protocol: 'http:' },
  document: { visibilityState: 'visible', getElementById: (id) => els['#' + id] },
  requestAnimationFrame: (cb) => { cb(); return 1; },
  cancelAnimationFrame: () => {},
  setInterval: () => 1, clearInterval: () => {},
  setTimeout, clearTimeout,
  escHtml: (s) => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),
  fetch: async (url) => {
    if (url.endsWith('/export?format=json')) return { ok: true, json: async () => repPayload };
    if (url.endsWith('/api/backtests/bt_test_1')) return { ok: true, json: async () => doneJob };
    if (url.includes('/api/backtests?limit=')) return { ok: true, json: async () => ({ jobs: [activeJob] }) };
    return { ok: true, json: async () => ({ strategies: [], accounts: [], found: false, terminals: [] }) };
  },
};
ctx.window = ctx;
vm.runInNewContext(fs.readFileSync('dashboard/js/pages/backtest-page.js', 'utf8'), ctx);
(async () => {
  await ctx.BacktestPage.mount(root);
  await inspectBtn.onclick();
  await new Promise(r => setTimeout(r, 30));
  ctx.BacktestPage._state.mcCfg.spaghetti = true;
  tabs[2].onclick(); // monte_carlo
  const mcHtml = detailWrap.innerHTML;
  tabs[3].onclick(); // wfo
  const wfoHtml = detailWrap.innerHTML;
  console.log(JSON.stringify({ mcHtml, wfoHtml }));
})();
"""
    res = _run_node(clean_e2e)
    assert "<img" not in res["mcHtml"] and "<script>" not in res["mcHtml"], res["mcHtml"]
    assert "Interactive Monte Carlo What-If Simulator" in res["mcHtml"]
    assert "Diagnostic Monte Carlo Preview (Phase 2 Skipped)" in res["mcHtml"]
    assert "Limit 10.0%" in res["mcHtml"]
    assert "120 raw paths" in res["mcHtml"]
    assert 'class="bt-tl"' in res["wfoHtml"] and "fast=10" in res["wfoHtml"]


def test_3_7_index_html_chat_escapes_user_and_api_html():
    html = (DASH / "index.html").read_text(encoding="utf-8")
    m = re.search(r"function initChat\(\)\s*\{(.*?)\n\}\s*\n", html, re.S)
    assert m
    esc_m = re.search(r"function _escHtml\([^)]*\)\s*\{[^}]+\}", html)
    esc_src = esc_m.group(0) if esc_m else "function _escHtml(s){return String(s);}"
    fn_src = "function initChat() {" + m.group(1) + "\n}"

    script = f"""
{esc_src}
const msgs = {{ innerHTML: '', scrollTop: 0, scrollHeight: 0 }};
const input = {{ value: '<img src=x onerror=alert(1)>', style: {{}}, addEventListener: () => {{}} }};
let clickHandler = null;
const sendBtn = {{ addEventListener: (ev, cb) => {{ if (ev === 'click') clickHandler = cb; }} }};
const clearBtn = {{ addEventListener: () => {{}} }};
const document = {{
  getElementById: (id) => id === 'chat-input' ? input : id === 'chat-send' ? sendBtn : id === 'chat-messages' ? msgs : id === 'clear-chat' ? clearBtn : null,
  querySelectorAll: () => [],
}};
const DS = {{
  getCommandCenter: async () => ({{ equity: 10000, balance: 10000, unrealized: 0, today_pnl: 0 }}),
  sendChat: async () => ({{ reply: '<svg onload=alert(1)>', model: 'mock' }}),
}};
const lucide = {{ createIcons: () => {{}} }};
const fmtIST = () => '12:00:00';
{fn_src}
initChat();
clickHandler();
setTimeout(() => console.log(JSON.stringify({{ html: msgs.innerHTML }})), 20);
"""
    res = _run_node(script)
    assert "<img" not in res["html"] and "<svg" not in res["html"], res["html"]


# ── 3.7g HTML/JS column & gauge mismatches ──────────────────────────────────


def test_3_7_options_page_colspan_matches_15_column_header():
    html = (DASH / "index.html").read_text(encoding="utf-8")
    m = re.search(r'<table class="data-table opts-chain-tbl"[^>]*>\s*<thead>(.*?)</thead>', html, re.S)
    assert m
    last_tr = re.findall(r"<tr>(.*?)</tr>", m.group(1), re.S)[-1]
    th_count = len(re.findall(r"<th\b", last_tr))
    assert th_count == 15

    script = r"""
const fs = require('fs');
const vm = require('vm');
const tb = { innerHTML: '' };
const makeDummy = () => ({ innerHTML: '', value: '', style: {}, className: '', addEventListener: () => {} });
const ctx = {
  console: { log: () => {}, warn: () => {}, error: () => {} },
  setInterval: () => 1, clearInterval: () => {},
  fetch: (url) => Promise.resolve({ ok: true, json: async () => ({ available: false, reason: 'closed' }) }),
  document: {
    readyState: 'loading',
    getElementById: (id) => (id === 'opts-nifty-chain' || id === 'opts-bnf-chain') ? tb : makeDummy(),
    addEventListener: () => {},
  },
  setTimeout,
};
ctx.window = ctx;
vm.runInNewContext(fs.readFileSync('dashboard/js/pages/options-page.js', 'utf8'), ctx);
ctx.optionsPage.refresh();
setTimeout(() => console.log(JSON.stringify({ html: tb.innerHTML })), 30);
"""
    res = _run_node(script)
    assert f'colspan="{th_count}"' in res["html"], res["html"]


def test_3_7_risk_page_drawdown_gauge_uses_drawdown_metric_not_daily_loss_pct():
    script = r"""
const fs = require('fs');
const vm = require('vm');
const makeEl = () => ({ innerHTML: '', textContent: '', style: {}, className: '', dataset: {}, addEventListener: () => {}, querySelector: () => null, querySelectorAll: () => [] });
const els = new Proxy({}, { get: (t, k) => (t[k] || (t[k] = makeEl())) });
const ctx = {
  console: { log: () => {}, warn: () => {}, error: () => {} },
  setInterval: () => 1, clearInterval: () => {},
  fetch: () => Promise.resolve({
    ok: true,
    json: async () => ({
      overall_status: 'WARNING',
      daily_loss_pct: 1.2,
      daily_loss_limit: 4.0,
      drawdown_pct: 6.4,
      max_drawdown_pct: 10.0,
      overall_loss: 640.0,
      open_heat_pct: 1.0,
      max_heat_pct: 6.0,
      correlation_pct: 0.0,
      max_correlation_pct: 2.0,
      flags: [],
      exposure: [],
      accounts: [],
    }),
  }),
  EventSource: function() { this.addEventListener = () => {}; this.close = () => {}; },
  document: {
    readyState: 'loading',
    getElementById: (id) => els[id],
    querySelector: () => makeEl(),
    querySelectorAll: () => [],
    addEventListener: () => {},
  },
  setTimeout,
};
ctx.window = ctx;
ctx.ConnMgr = { on: () => {}, isMock: () => false };
vm.runInNewContext(fs.readFileSync('dashboard/js/pages/risk-page.js', 'utf8'), ctx);
ctx.riskPage.refresh();
setTimeout(() => console.log(JSON.stringify({ ddGaugeHtml: els['risk-gauge-dd'].innerHTML, ddBanner: els['risk-status-banner'].innerHTML })), 30);
"""
    res = _run_node(script)
    assert "6.40%" in res["ddGaugeHtml"], f"Drawdown gauge rendered daily_loss_pct (1.20%) instead of drawdown_pct (6.40%): {res['ddGaugeHtml']}"
