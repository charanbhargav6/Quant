"""P8 unit & E2E tests: Permutation, Cost Stress, Sizing Comparison, Price-Path Null MC, Robustness Scorecard, Markdown/Workbench export, and /robustness-desk."""
import json
import pathlib
import sys
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_p8_permutation_cost_sizing_price_path_and_scorecard():
    from backtesting.pipeline import phases as P
    from backtesting.pipeline.engine import BacktestContext
    from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy

    # 1) Permutation test distinguishes edge vs zero-mean noise
    rng = np.random.default_rng(123)
    p_edge = P.run_permutation_test(rng.normal(0.35, 0.8, 80), n_perm=1000, seed=1)
    p_null = P.run_permutation_test(rng.normal(0.0, 0.8, 80), n_perm=1000, seed=2)
    assert p_edge["significant"] is True and p_edge["p_value"] < 0.01
    assert p_null["p_value"] > 0.05

    # 2) Cost stress curve exact break-even multiple
    fake_trades = [{"r": 0.4, "rg": 0.6, "c": 0.2, "rg_": 0} for _ in range(40)]
    cs = P.run_cost_stress_curve(fake_trades)
    assert abs(cs["breakeven_cost_multiple"] - 3.0) < 1e-6
    assert cs["rows"]["3x"]["expectancy_r"] == 0.0

    # 3) Extended MC metrics + WFO plateau selection + price-path MC + scorecard
    n = 3600
    times = pd.date_range("2025-01-01", periods=n, freq="15min", tz="UTC")
    rets = 0.00025 * np.sin(np.linspace(0, 10 * np.pi, n)) + rng.normal(0.0, 0.0007, n)
    c = 1.10 * np.exp(np.cumsum(rets))
    o = np.r_[1.10, c[:-1]]
    df = pd.DataFrame({
        "time": times, "open": o, "high": np.maximum(o, c) + 0.0004,
        "low": np.minimum(o, c) - 0.0004, "close": c,
        "volume": np.full(n, 250.0), "spread": np.full(n, 0.0001),
    })

    class _OscStrat(Strategy):
        key = "osc_mock"
        GATE_POLICY = "agnostic"
        PARAMS = (ParamSpec("step", 16.0, 8.0, 24.0, 8.0, "int"),)

        def generate(self, d):
            out = Signals.empty(len(d))
            out.tp_dist = np.full(len(d), 0.0040)
            out.max_hold_bars = np.full(len(d), 8.0)
            st = int(self.params["step"])
            for j in range(15, len(d) - 10, st):
                out.direction[j] = 1
                out.risk_dist[j] = 0.0020
            return out

    ctx = BacktestContext(df, "EURUSD=X", _OscStrat(), contract_size=100_000.0, bar_minutes=15)
    res = ctx.run()
    assert len(res["trades"]) >= 30

    mc = P.run_monte_carlo(res["trades"])
    mm = mc["metrics"]
    for k in ("shuffle", "skip_noise", "equity_fan", "dd_hist", "convergence", "permutation", "cost_stress_curve", "sizing_compare"):
        assert k in mm, f"missing MC upgrade key {k}"
    assert len(mm["equity_fan"]["block"]["p50"]) >= 5

    wf = P.run_wfo(ctx, plateau_selection=True)
    if wf.get("windows"):
        assert 0.0 <= wf["metrics"]["param_stability"] <= 1.0
        assert wf["metrics"]["plateau_selection"] is True

    se = P.run_sensitivity(ctx)
    mt = P.run_multiple_testing_audit(ctx, res["trades"], n_candidates=4)
    pp = P.run_price_path_mc(ctx, n_paths=6, block_bars=20, seed=7, baseline_res=res)
    assert pp["skipped"] is False and pp["n_paths"] == 6 and 0.0 <= pp["real_percentile"] <= 1.0

    # Price-path MC safely skips when aux_data is required
    ctx_aux = BacktestContext(df, "EURUSD=X", _OscStrat(), contract_size=100_000.0, aux_data={"XAUUSD=X": df})
    assert P.run_price_path_mc(ctx_aux, n_paths=3)["skipped"] is True

    sc = P.compute_robustness_scorecard({}, mc, wf, se, mt, price_path_res=pp)
    assert 0.0 <= sc["total"] <= 100.0 and sc["grade"][0] in ("A", "B", "C", "D") and len(sc["components"]) >= 7


def test_p8_end_to_end_runner_markdown_workbench_and_route(tmp_path, monkeypatch):
    from flask import Flask
    from backtesting.pipeline import runner, settings as S, store
    from core import backtest_endpoints as be

    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_p8.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(S, "MIN_TRADES", 5)
    monkeypatch.setattr(runner.notify, "send_telegram", lambda *a, **k: True)
    monkeypatch.setattr(be, "get_manager", lambda *a, **k: None)

    n = 4800
    rng = np.random.default_rng(77)
    times = pd.date_range("2025-01-01", periods=n, freq="15min", tz="UTC")
    c = 1.10 * np.exp(np.cumsum(0.00022 * np.sin(np.linspace(0, 8 * np.pi, n)) + rng.normal(0.0, 0.0007, n)))
    o = np.r_[1.10, c[:-1]]
    csv_p = tmp_path / "p8.csv"
    pd.DataFrame({
        "time": times, "open": o, "high": np.maximum(o, c) + 0.0004,
        "low": np.minimum(o, c) - 0.0004, "close": c,
        "volume": np.full(n, 200.0), "spread": np.full(n, 0.0001),
    }).to_csv(csv_p, index=False)

    jid = store.create_job("custom:ema_cross_smoke", "EURUSD=X", 50, {
        "data_path": str(csv_p), "timeframe": "15m", "contract_size": 100_000.0,
        "cache_only": True, "wfo_plateau": True, "price_path_n": 6,
    }, name="RobustnessP8E2E", lineage_id="lin_p8")
    runner.run_job(jid)
    job = store.get_job(jid)
    assert "robustness_score" in job["summary"]
    assert "perm_p_value" in job["summary"]

    app = Flask(__name__)
    be.register_backtest_routes(app)
    client = app.test_client()

    r_md = client.get(f"/api/backtests/{jid}/export?format=md")
    assert r_md.status_code == 200 and b"Robustness Scorecard" in r_md.data

    r_wb = client.get(f"/api/backtests/{jid}/export?format=workbench")
    assert r_wb.status_code == 200
    wb = json.loads(r_wb.data)
    assert "stitched_trades" in wb and "cost_stress" in wb and "scorecard" in wb and "sizing" in wb

    r_ui = client.get("/robustness-desk")
    assert r_ui.status_code == 200 and b"CRAVE ROBUSTNESS DESK" in r_ui.data and b"Cost Stress Sweep" in r_ui.data
