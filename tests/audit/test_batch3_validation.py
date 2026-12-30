"""Batch 3 Step 1 audit verification tests for validation/portfolio/report/runner (3.2, 3.3, 3.6, 3.8).

Verifies CSCV PBO, WFO purge/embargo, portfolio correlation/annualization, firm report rendering,
and per-leg / WFO preflight validation gates.
"""
from __future__ import annotations

import json
import numpy as np
import pandas as pd
import pytest

from backtesting.pipeline import phases as P, portfolio as PF, report as RP, runner as RN, settings as S, store
from backtesting.pipeline.engine import BacktestContext, summarize
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy


def _make_15m_df(n: int = 300, px0: float = 1.10, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    t = pd.date_range("2025-01-01", periods=n, freq="15min", tz="UTC")
    rets = rng.normal(0.0, 0.001, n)
    c = px0 * np.exp(np.cumsum(rets))
    o = np.r_[px0, c[:-1]]
    return pd.DataFrame({
        "time": t,
        "open": o,
        "high": np.maximum(o, c) + px0 * 0.0005,
        "low": np.minimum(o, c) - px0 * 0.0005,
        "close": c,
        "volume": np.full(n, 150.0),
        "spread": np.full(n, px0 * 0.0001),
    })


# ── 3.2 phases.py ─────────────────────────────────────────────────────────────


def test_3_2_skip_noise_divides_by_kept_count_not_total_n():
    trades = [{"r": 1.0, "rg": 1.05, "c": 0.05} for _ in range(60)]
    mc = P.run_monte_carlo(trades)
    exp_p5 = mc["metrics"]["skip_noise"]["exp_p5"]
    # Dropping 15% of +1.0R trades and subtracting U(0, 0.05) should leave mean ~0.975 (p5 > 0.90), not ~0.75
    assert exp_p5 >= 0.90, f"skip_noise exp_p5 diluted by n instead of cnt: {exp_p5}"


def test_3_2_pbo_cscv_tied_and_zero_columns_not_zero():
    pbo_zero = P.compute_pbo_cscv(np.zeros((100, 10)))
    pbo_same = P.compute_pbo_cscv(np.tile(np.linspace(-0.01, 0.02, 100)[:, None], (1, 10)))
    assert pbo_zero["pbo"] is None and "zero-variance" in pbo_zero.get("reason", ""), pbo_zero
    assert pbo_same["pbo"] is not None and pbo_same["pbo"] >= 0.45, pbo_same


def test_3_2_wfo_1d_embargo_does_not_drop_oos_bars_when_clip_is_exits():
    n = 480
    t = pd.date_range("2024-01-01", periods=n, freq="1D", tz="UTC")
    df = pd.DataFrame({
        "time": t,
        "open": np.full(n, 1.10),
        "high": np.full(n, 1.12),
        "low": np.full(n, 1.09),
        "close": np.full(n, 1.11),
        "volume": np.full(n, 100.0),
        "spread": np.zeros(n),
    })

    # Find exact first OOS bar b of window 0 for 1d WFO (240d IS, 60d OOS)
    warm = min(S.scale_bars_from_15m(300, 1440, min_bars=15), n // 4)
    b_idx = int(t.get_indexer([t[warm] + pd.Timedelta(days=240)])[0])

    class _FirstOosBarStrat(Strategy):
        key = "first_oos_bar"
        TIMEFRAME = "1d"
        GATE_POLICY = "agnostic"

        def generate(self, d):
            sig = Signals.empty(len(d))
            # Fire 25 IS trades so MIN_IS_TRADES=20 passes, plus 1 signal strictly at OOS start bar b_idx
            for j in range(15, 220, 8):
                sig.direction[j] = 1
                sig.risk_dist[j] = 0.01
                sig.conf[j] = 90.0
            if b_idx < len(d):
                sig.direction[b_idx] = 1
                sig.risk_dist[b_idx] = 0.01
                sig.conf[b_idx] = 90.0
            sig.max_hold_bars = np.full(len(d), 2.0)
            return sig

    ctx = BacktestContext(df, "EURUSD=X", _FirstOosBarStrat(), contract_size=100_000.0, bar_minutes=1440)
    wf = P.run_wfo(ctx, clip_is_exits=True, return_oos_trades=True)
    oos_sig_bars = {tr["i"] for tr in wf.get("oos_trades_list", [])}
    assert b_idx in oos_sig_bars, f"First OOS bar {b_idx} dropped by EMBARGO_BARS=5 on 1d even with clip_is_exits=True: got {sorted(oos_sig_bars)}"


def test_3_2_wfo_respects_ctx_base_cfg_risk_per_trade():
    df = _make_15m_df(n=13000, seed=12)

    class _Every12(Strategy):
        key = "every12"
        TIMEFRAME = "15m"
        GATE_POLICY = "agnostic"

        def generate(self, d):
            sig = Signals.empty(len(d))
            sig.direction[20::12] = 1
            sig.risk_dist[20::12] = 0.002
            sig.conf[20::12] = 90.0
            sig.tp_dist = np.full(len(d), 0.004)
            sig.max_hold_bars = np.full(len(d), 4.0)
            return sig

    ctx_1 = BacktestContext(df, "EURUSD=X", _Every12(), contract_size=100_000.0, bar_minutes=15)
    ctx_5 = BacktestContext(df, "EURUSD=X", _Every12(), contract_size=100_000.0, bar_minutes=15)
    ctx_5.base_cfg = ctx_5.config(risk_per_trade=0.05)

    wf_1 = P.run_wfo(ctx_1)
    wf_5 = P.run_wfo(ctx_5)
    ret_1 = wf_1["metrics"]["oos"]["return_pct"]
    ret_5 = wf_5["metrics"]["oos"]["return_pct"]
    assert abs(ret_1) > 0.1
    assert ret_5 == pytest.approx(ret_1 * 5.0, rel=0.05), f"Expected 5x return_pct for 5% risk, got {ret_5} vs {ret_1}"


def test_3_2_sensitivity_uses_sens_steps_and_treats_dead_neighbors_as_collapsed(monkeypatch):
    n = 800
    t = pd.date_range("2025-01-01", periods=n, freq="15min", tz="UTC")
    df = pd.DataFrame({
        "time": t,
        "open": np.full(n, 1.10),
        "high": np.full(n, 1.112),
        "low": np.full(n, 1.099),
        "close": np.full(n, 1.11),
        "volume": np.full(n, 150.0),
        "spread": np.zeros(n),
    })

    class _CliffDeadStrat(Strategy):
        key = "cliff_dead"
        TIMEFRAME = "15m"
        GATE_POLICY = "agnostic"
        PARAMS = (ParamSpec("mode_p", 10, 0, 20, 1, "int"),)

        def generate(self, d):
            sig = Signals.empty(len(d))
            # Positive edge at baseline mode_p == 10; any nudge kills trades (<10)
            if int(self.params["mode_p"]) == 10:
                sig.direction[20::15] = 1
                sig.risk_dist[20::15] = 0.005
                sig.tp_dist = np.full(len(d), 0.01)
                sig.conf[:] = 90.0
            return sig

    monkeypatch.setitem(S.SENS, "STEPS", (-1, 1))
    ctx = BacktestContext(df, "EURUSD=X", _CliffDeadStrat(), contract_size=100_000.0, bar_minutes=15)
    se = P.run_sensitivity(ctx)
    row = next(r for r in se["params"] if r["param"] == "mode_p")
    steps_seen = {nb["step"] for nb in row["neighbours"]}
    assert steps_seen == {-1, 1}, f"run_sensitivity ignored S.SENS['STEPS']: {steps_seen}"
    assert row["class"] == "SPIKE", f"Dead neighbors (<10 trades) classified as {row['class']} instead of SPIKE"


def test_3_2_sensitivity_heatmap_uses_sp_step():
    df = _make_15m_df(n=800, seed=4)

    class _WideRangeStrat(Strategy):
        key = "wide_range"
        TIMEFRAME = "15m"
        GATE_POLICY = "agnostic"
        PARAMS = (
            ParamSpec("p1", 10, 0, 100, 1, "int"),
            ParamSpec("p2", 20, 0, 100, 1, "int"),
        )

        def generate(self, d):
            sig = Signals.empty(len(d))
            sig.direction[20::15] = 1
            sig.risk_dist[20::15] = 0.002
            sig.tp_dist = np.full(len(d), 0.004)
            sig.conf[:] = 90.0
            return sig

    ctx = BacktestContext(df, "EURUSD=X", _WideRangeStrat(), contract_size=100_000.0, bar_minutes=15)
    hm = P.run_sensitivity_heatmap(ctx, steps=5)
    assert hm["ok"] is True
    # p1 has base=10, step=1 -> 5-step centered grid should be [8, 9, 10, 11, 12], not [0, 10, 20, 30]
    assert hm["labels1"] == [8, 9, 10, 11, 12] or hm["labels2"] == [8, 9, 10, 11, 12], (hm["param1"], hm["labels1"], hm["param2"], hm["labels2"])


def test_3_2_price_path_mc_runs_when_aux_only_has_econ_events():
    df = _make_15m_df(n=200, seed=5)

    class _PlainStrat(Strategy):
        key = "plain_econ"
        TIMEFRAME = "15m"
        GATE_POLICY = "agnostic"

        def generate(self, d):
            sig = Signals.empty(len(d))
            sig.direction[10::15] = 1
            sig.risk_dist[10::15] = 0.002
            sig.conf[:] = 90.0
            return sig

    ctx = BacktestContext(
        df, "EURUSD=X", _PlainStrat(), contract_size=100_000.0, bar_minutes=15,
        aux_data={"econ_events": [{"event_utc": "2025-01-01T12:00:00Z"}]},
    )
    pp = P.run_price_path_mc(ctx, n_paths=3, block_bars=10, seed=1)
    assert pp["skipped"] is False and pp["n_paths"] == 3, pp


# ── 3.3 portfolio.py & runner.py _run_portfolio_job ──────────────────────────


def test_3_3_portfolio_rejects_exit_bar_overlap_when_max_total_open_is_1():
    df = _make_15m_df(n=100, seed=8)

    class _BarIdxStrat(Strategy):
        key = "bar_idx_ov"
        GATE_POLICY = "agnostic"
        PARAMS = (ParamSpec("sig_bar", 9, 0, 100, 1, "int"),)

        def generate(self, d):
            sig = Signals.empty(len(d))
            sig.direction[int(self.params["sig_bar"])] = 1
            sig.conf[:] = 90.0
            sig.risk_dist[:] = 0.005
            sig.max_hold_bars = np.full(len(d), 2.0)  # bar 9->e=10..xb=11; bar 10->e=11..xb=12
            return sig

    c1 = BacktestContext(df, "EURUSD=X", _BarIdxStrat({"sig_bar": 9}), contract_size=100_000.0, bar_minutes=15)
    c2 = BacktestContext(df, "GBPUSD=X", _BarIdxStrat({"sig_bar": 10}), contract_size=100_000.0, bar_minutes=15)
    pf = PF.PortfolioBacktest({"EURUSD=X": c1, "GBPUSD=X": c2}, max_total_open=1, max_corr=0.99)
    res = pf.run()
    assert res["skipped_portfolio"]["max_total_open"] >= 1, f"Exit-bar overlap allowed: {res['trades']}"


def test_3_3_portfolio_multi_tf_corr_not_diluted_by_zero_padding():
    t15 = pd.date_range("2025-01-01", periods=200, freq="15min", tz="UTC")
    px15 = 1.10 + 0.002 * np.sin(np.linspace(0, 10, 200))
    df15 = pd.DataFrame({
        "time": t15, "open": px15, "high": px15 + 0.001, "low": px15 - 0.001,
        "close": px15, "volume": np.full(200, 100.0), "spread": np.zeros(200),
    })
    df1h = df15.iloc[::4].reset_index(drop=True)

    class _AtBarStrat(Strategy):
        key = "at_bar"
        GATE_POLICY = "agnostic"
        PARAMS = (ParamSpec("sig_bar", 10, 0, 200, 1, "int"),)

        def generate(self, d):
            sig = Signals.empty(len(d))
            sig.direction[int(self.params["sig_bar"])] = 1
            sig.conf[:] = 90.0
            sig.risk_dist[:] = 0.005
            sig.max_hold_bars = np.full(len(d), 4.0)
            return sig

    c_15m = BacktestContext(df15, "EURUSD=X", _AtBarStrat({"sig_bar": 120}), contract_size=100_000.0, bar_minutes=15)
    c_1h = BacktestContext(df1h, "GBPUSD=X", _AtBarStrat({"sig_bar": 30}), contract_size=100_000.0, bar_minutes=60)
    pf = PF.PortfolioBacktest({"EURUSD=X": c_15m, "GBPUSD=X": c_1h}, max_total_open=5, max_corr=0.70)
    res = pf.run()
    assert res["skipped_portfolio"]["correlation"] >= 1, "Identical price series across 15m/1h bypassed max_corr=0.70"


def test_3_3_portfolio_quote_rate_handles_jpy_cross():
    n = 60
    t = pd.date_range("2025-01-01", periods=n, freq="1h", tz="UTC")
    df_jpy = pd.DataFrame({
        "time": t, "open": np.full(n, 160.0), "high": np.full(n, 161.0),
        "low": np.full(n, 159.0), "close": np.full(n, 160.5),
        "volume": np.full(n, 100.0), "spread": np.zeros(n),
    })

    class _JpyTrade(Strategy):
        key = "jpy_tr"
        TIMEFRAME = "1h"
        GATE_POLICY = "agnostic"

        def generate(self, d):
            sig = Signals.empty(len(d))
            sig.direction[10] = 1
            sig.risk_dist[10] = 1.0
            sig.tp_dist = np.full(len(d), 1.0)
            sig.conf[:] = 90.0
            return sig

    ctx = BacktestContext(df_jpy, "EURJPY=X", _JpyTrade(), contract_size=100_000.0, deposit=10_000.0, bar_minutes=60)
    pf = PF.PortfolioBacktest({"EURJPY=X": ctx}, deposit=10_000.0, sizing_mode="compounding")
    res = pf.run(apply_costs=False)
    # 1% of $10,000 = $100 risk. With sl_dist=1.0 JPY (~$0.0067/JPY), 100k contract -> ~0.15 lots (NOT 0.001 / margin-skipped at 1.0 USD/JPY)
    assert len(res["trades"]) == 1
    assert res["trades"][0]["size"] >= 0.05, f"EURJPY=X sized assuming 1 JPY == 1 USD: lots={res['trades'][0]['size']}"


def test_3_3_portfolio_compounding_return_pct_matches_compounded_return():
    n = 120
    t = pd.date_range("2025-01-01", periods=n, freq="1h", tz="UTC")
    df = pd.DataFrame({
        "time": t, "open": np.full(n, 1.10), "high": np.full(n, 1.12),
        "low": np.full(n, 1.098), "close": np.full(n, 1.11),
        "volume": np.full(n, 100.0), "spread": np.zeros(n),
    })

    class _SeqComp(Strategy):
        key = "seq_comp"
        GATE_POLICY = "agnostic"

        def generate(self, d):
            sig = Signals.empty(len(d))
            sig.tp_dist = np.full(len(d), np.nan)
            for j in range(5, 100, 10):
                sig.direction[j] = 1
                sig.risk_dist[j] = 0.005
                sig.tp_dist[j] = 0.015  # +3R each
                sig.conf[j] = 90.0
            return sig

    c1 = BacktestContext(df, "EURUSD=X", _SeqComp(), contract_size=100_000.0, deposit=10_000.0, bar_minutes=60)
    pf = PF.PortfolioBacktest({"EURUSD=X": c1}, deposit=10_000.0, sizing_mode="compounding")
    res = pf.run(apply_costs=False, risk_per_trade=0.05)
    m = res["metrics"]
    assert m["return_pct"] == pytest.approx(m["compounded_return_pct"], abs=0.05)


def test_3_3_runner_portfolio_loads_aux_symbols_and_records_wfo_sens_detail(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "pf_aux.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(S, "MIN_TRADES", 5)
    monkeypatch.setitem(S.WFO, "IS_DAYS", 12)
    monkeypatch.setitem(S.WFO, "OOS_DAYS", 6)
    store._schema_ready.clear()
    monkeypatch.setattr(RN.notify, "send_telegram", lambda *a, **k: True)

    n = 4000
    t = pd.date_range("2025-01-01", periods=n, freq="15min", tz="UTC")
    p1, p2, p_aux = tmp_path / "s1.csv", tmp_path / "s2.csv", tmp_path / "aux.csv"
    for idx, (p, px0) in enumerate(((p1, 1.10), (p2, 2500.0), (p_aux, 1.25))):
        c = px0 * np.exp(0.0006 * np.arange(n) + 0.0008 * np.sin(np.linspace(0, 12 * np.pi, n) + idx))
        o = np.r_[px0, c[:-1]]
        pd.DataFrame({
            "time": t, "open": o, "high": np.maximum(o, c) + px0 * 0.001,
            "low": np.minimum(o, c) - px0 * 0.0002, "close": c,
            "volume": np.full(n, 200.0), "spread": np.full(n, px0 * 0.0001),
        }).to_csv(p, index=False)

    saw_aux = []

    class _AuxPfStrat(Strategy):
        key = "aux_pf"
        TIMEFRAME = "15m"
        GATE_POLICY = "agnostic"
        AUX_SYMBOLS = ("USDCAD=X",)
        PARAMS = (ParamSpec("step", 16, 8, 24, 8, "int"),)

        def generate(self, d):
            return Signals.empty(len(d))

        def generate_with_context(self, d, data_ctx):
            aux = (data_ctx or {}).get("aux") or {}
            saw_aux.append("USDCAD=X" in aux)
            sig = Signals.empty(len(d))
            sig.tp_dist = np.full(len(d), np.nan)
            sig.max_hold_bars = np.full(len(d), 8.0)
            st = int(self.params["step"])
            for j in range(20, len(d), st):
                sig.direction[j] = 1
                sig.risk_dist[j] = float(d["close"].iloc[j]) * 0.002
                sig.tp_dist[j] = float(d["close"].iloc[j]) * 0.004
                sig.conf[j] = 90.0
            return sig

    monkeypatch.setattr(RN, "resolve", lambda ref, sym=None: (_AuxPfStrat(), {"name": "AuxPF", "symbol": sym or "EURUSD=X", "lineage_id": "lin_aux_pf"}))
    opts = {
        "symbols": ["EURUSD=X", "XAUUSD=X"],
        "data_paths": {"EURUSD=X": str(p1), "XAUUSD=X": str(p2), "USDCAD=X": str(p_aux)},
        "timeframe": "15m",
        "contract_size": 1000.0,
        "friction_profile": "zero",
        "cache_only": True,
    }
    jid = store.create_job("aux_pf", "EURUSD=X,XAUUSD=X", 45, opts, name="AuxPF", lineage_id="lin_aux_pf")
    RN.run_job(jid)
    snap = store.read_snapshot(jid)
    assert saw_aux and all(saw_aux), "AUX_SYMBOLS not loaded in _run_portfolio_job"
    assert snap["phases"]["wfo"].get("detail", {}).get("windows"), "Missing wfo detail.windows in portfolio snapshot"
    assert snap["phases"]["sensitivity"].get("detail", {}).get("params"), "Missing sensitivity detail.params in portfolio snapshot"


# ── 3.6 report.py ─────────────────────────────────────────────────────────────


def test_3_6_report_html_renders_wfe_and_workbench_includes_pbo_and_axis_labels(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "rep.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    store._schema_ready.clear()

    jid = store.create_job("s", "EURUSD=X", 180)
    st = store.JobState(jid, {"created_at": store.now(), "strategy_ref": "s", "strategy_name": "S", "symbol": "EURUSD=X", "days": 180})
    st.phase_done("data", "pass")
    st.phase_done("backtest", "pass", metrics={"trades": 10, "return_pct": 5.0}, detail={"is_oos": {"is_pct": 70, "is_metrics": {"trades": 10}}})
    st.phase_done("wfo", "pass", metrics={"wfe": 0.85, "windows": 3}, detail={"windows": []})
    st.phase_done("sensitivity", "pass", metrics={"class_counts": {"PLATEAU": 1}}, detail={
        "heatmap": {"ok": True, "param1": "p1", "param2": "p2", "labels1": [8, 9, 10], "labels2": [18, 20, 22],
                    "grid": [[0.1, 0.2, 0.1], [0.2, 0.3, 0.2], [0.1, 0.2, 0.1]],
                    "baseline": {"p1": 10, "p2": 20, "expectancy_r": 0.3}},
        "multiple_testing": {"dsr": {"dsr": 0.97, "n_trials": 5}, "pbo": {"pbo": 0.12}},
    })
    st.finish("completed", "ROBUST", "ok", {"trades": 10})
    st.close()

    rep = RP.build_firm_report(jid)
    html = RP.render_firm_html(rep)
    wb = RP.render_workbench_payload(rep)
    assert "WFE (OOS/IS): <b>0.85</b>" in html
    assert wb.get("pbo") == {"pbo": 0.12}
    assert wb["nudge"].get("row_labels") == [8, 9, 10]
    assert wb["nudge"].get("col_labels") == [18, 20, 22]


def test_3_6_report_capital_suitability_converts_jpy_cross():
    cap = RP._compute_capital_suitability(
        [{"sym": "EURJPY=X", "sl_dist": 0.50, "ep": 160.0}],
        deposit=10_000.0, leverage=100, risk=0.01, contract_size=100_000.0,
        bt_metrics={"max_dd_pct": 8.0}, mc_metrics={},
    )
    # 0.01 lot * 0.50 JPY * 100k / 160 = $3.125 risk -> 1% risk min cap ~$312 (clamped $500), NOT $50,000!
    assert cap["minimum_viable_capital_usd"] < 2000.0, cap


# ── 3.8 portfolio leg matching, WFO preflight, and K>=150 DSR ─────────────────


def test_3_8a_legs_individually_validated_requires_matching_code_hash_params_tf(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "leg_val.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    store._schema_ready.clear()

    jid = store.create_job("strat_x", "EURUSD=X", 180, {"timeframe": "15m"}, name="StratX")
    store.update_job(
        jid,
        status="completed",
        verdict="ROBUST",
        summary={"validation_level": "full"},
        provenance={"code_hash": "old_hash", "timeframe": "15m", "resolved_strategy_params": {"p": 10}},
    )
    leg_info_map = {
        "strat_x::EURUSD=X": {
            "strategy_ref": "strat_x",
            "symbol": "EURUSD=X",
            "timeframe": "1h",
            "code_hash": "new_hash",
            "params": {"p": 20},
        }
    }
    assert RN._legs_individually_validated(leg_info_map) is False


def test_3_8b_preflight_warns_or_rejects_insufficient_days_for_wfo_timeframe():
    assert hasattr(RN, "preflight_wfo_days"), "runner.preflight_wfo_days missing"
    pf_bad = RN.preflight_wfo_days(days=180, bar_minutes=60)
    assert pf_bad["ok"] is False and pf_bad["min_days_needed"] > 180, pf_bad
    pf_ok = RN.preflight_wfo_days(days=240, bar_minutes=60)
    assert pf_ok["ok"] is True, pf_ok
    from flask import Flask
    from core.backtest_endpoints import register_backtest_routes
    app = Flask(__name__)
    register_backtest_routes(app)
    resp = app.test_client().post("/api/backtests/run", json={
        "strategy_ref": "custom:ema_cross_smoke", "symbol": "EURUSD=X",
        "timeframe": "1h", "days": 120, "strict_preflight": True,
    })
    assert resp.status_code == 400
    assert resp.get_json()["preflight"]["ok"] is False


def test_3_8c_heavy_mining_k150_diverse_strategies_rejected_by_dsr():
    rng = np.random.default_rng(42)
    n = 4000
    t = pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC")
    c = 1.10 * np.exp(np.cumsum(rng.normal(0.0, 0.0015, n)))
    o = np.r_[1.10, c[:-1]]
    df = pd.DataFrame({
        "time": t, "open": o, "high": np.maximum(o, c) + 0.0005,
        "low": np.minimum(o, c) - 0.0005, "close": c,
        "volume": np.full(n, 100.0), "spread": np.zeros(n),
    })

    class _DiverseStrat(Strategy):
        key = "div_k150"
        GATE_POLICY = "agnostic"
        TIMEFRAME = "1h"
        PARAMS = (
            ParamSpec("fast", 10, 2, 40, 2, "int"),
            ParamSpec("slow", 40, 15, 140, 5, "int"),
            ParamSpec("phase", 0, 0, 10, 1, "int"),
        )

        def generate(self, d):
            nd = len(d)
            cl = d["close"]
            f = cl.ewm(span=int(self.params["fast"]), adjust=False).mean().to_numpy()
            s = cl.ewm(span=int(self.params["slow"]), adjust=False).mean().to_numpy()
            ph = int(self.params["phase"])
            up = (f > s) & (np.r_[False, f[:-1] <= s[:-1]])
            dn = (f < s) & (np.r_[False, f[:-1] >= s[:-1]])
            sig = Signals.empty(nd)
            sig.direction[:] = np.where(up, 1, np.where(dn, -1, 0))
            sig.conf[:] = 90.0
            if ph > 0:
                sig.direction[ph::(ph + 10)] = 0
            return sig

    reg = []
    best_t, best_p, best_trs = -1e9, None, None
    for i in range(150):
        f = int(rng.integers(2, 30))
        s = int(rng.integers(max(f + 5, 20), 130))
        ph = int(rng.integers(0, 6))
        p = {"fast": f, "slow": s, "phase": ph}
        ctx = BacktestContext(df, "EURUSD=X", _DiverseStrat(p), contract_size=100_000.0, bar_minutes=60)
        res = ctx.run()
        m = summarize(res["trades"], ctx=ctx)
        if m["trades"] >= 20:
            rets = [float(tr["r"]) for tr in res["trades"]]
            reg.append({
                "code_hash": f"fam_{i % 5}",
                "params_hash": store._hash_obj(p),
                "trades": m["trades"],
                "returns_json": json.dumps(rets),
            })
            if m["t_stat"] > best_t:
                best_t, best_p, best_trs = m["t_stat"], p, res["trades"]

    ctx_best = BacktestContext(df, "EURUSD=X", _DiverseStrat(best_p), contract_size=100_000.0, bar_minutes=60)
    mt_reg = P.run_multiple_testing_audit(ctx_best, best_trs, lineage_trials=reg, code_hash="fam_0")
    assert mt_reg["dsr"]["registry_trials"] >= 140
    assert mt_reg["dsr"]["dsr"] < S.DSR_MIN
    assert mt_reg["status"] == "FAIL"
