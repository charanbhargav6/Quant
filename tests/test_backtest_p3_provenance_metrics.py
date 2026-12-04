"""P3 unit tests: rich trade telemetry, MTM drawdown vs closed DD, extended metrics, trial registry & holdout audit."""
import pathlib
import sys
import tempfile
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtesting.pipeline import settings as S, store
from backtesting.pipeline.engine import BacktestContext, summarize
from backtesting.pipeline.strategies import Signals, Strategy


def test_rich_trade_log_and_mtm_drawdown_capture_intrabar_dip():
    # Construct 30 bars across 2 years boundary so yearly_breakdown & MTM dip both exercise
    times = pd.DatetimeIndex([
        pd.Timestamp("2024-12-20T00:00:00Z") + pd.Timedelta(days=i) for i in range(30)
    ])
    o = np.full(30, 100.0)
    h = np.full(30, 100.5)
    l = np.full(30, 99.5)
    c = np.full(30, 100.2)
    # Trade enters at bar 3 (o[3]=100.0, r=10.0), dips -0.8R at bar 5 (l[5]=92.0, c[5]=93.0),
    # recovers and closes +1R on bar 10 (h[10]=110.0, +partial or timeout win).
    l[5] = 92.0
    c[5] = 93.0
    h[10] = 110.5
    c[10] = 105.0

    df = pd.DataFrame({
        "time": times, "open": o, "high": h, "low": l, "close": c,
        "volume": np.full(30, 100.0), "spread": np.zeros(30),
    })

    class _SingleDipTrade(Strategy):
        key = "single_dip"
        GATE_POLICY = "agnostic"
        def generate(self, d):
            out = Signals.empty(len(d))
            out.direction[2] = 1
            out.risk_dist[2] = 10.0
            return out

    ctx = BacktestContext(df, "EURUSD=X", _SingleDipTrade(), contract_size=1000.0, deposit=10000.0, bar_minutes=1440)
    res = ctx.run()
    assert len(res["trades"]) == 1
    tr = res["trades"][0]
    for k in ("ep", "xp", "sl", "sl_dist", "mae_r", "mfe_r", "size", "sym"):
        assert k in tr, f"Missing trade field {k}"
    assert tr["ep"] == 100.0
    assert tr["sl"] == 90.0
    assert tr["sl_dist"] == 10.0
    assert tr["mae_r"] <= -0.79
    assert tr["mfe_r"] >= 1.0
    assert tr["size"] == round((10000.0 * S.RISK_PER_TRADE) / (10.0 * 1000.0), 4)

    m = summarize(res["trades"], ctx=ctx)
    # Closed-trade DD is 0 (single winning trade!), whereas MTM DD captures the -0.8R open drawdown!
    assert m["max_dd_r"] == 0.0
    assert m["mtm_max_dd_r"] >= 0.79
    assert m["mtm_max_dd_pct"] > 0.0
    assert "cagr_pct" in m and "sortino" in m and "calmar" in m
    assert m["exposure_pct"] > 0.0
    assert "2025" in m["yearly_breakdown"] or "2024" in m["yearly_breakdown"]


def test_trial_registry_and_holdout_eval_persistence(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_test.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")

    jid = store.create_job("strat_a", "EURUSD=X", 180, {"timeframe": "15m"}, name="Strat A", lineage_id="lin_1")
    store.update_job(jid, provenance={"code_hash": "abc123", "data_hash": "def456"})
    job = store.get_job(jid)
    assert job["provenance"]["code_hash"] == "abc123"

    store.record_trial(
        job_id=jid, lineage_id="lin_1", strategy_ref="strat_a", code_hash="abc123",
        params={"fast": 9}, symbol="EURUSD=X", timeframe="15m", data_hash="def456",
        window_key="wfo_1", split="is", is_sharpe=1.5, expectancy_r=0.22, trades=40, sharpe=1.5,
        returns=[0.5, -1.0, 1.2],
    )
    store.record_trial(
        job_id=jid, lineage_id="lin_1", strategy_ref="strat_a", code_hash="abc123",
        params={"fast": 12}, symbol="EURUSD=X", timeframe="15m", data_hash="def456",
        window_key="wfo_1", split="is", is_sharpe=0.9, expectancy_r=0.10, trades=38, sharpe=0.9,
    )
    assert store.count_trials("lin_1") == 2
    rows = store.get_lineage_trials("lin_1")
    assert len(rows) == 2

    idx1 = store.record_holdout_eval(
        job_id=jid, lineage_id="lin_1", strategy_ref="strat_a", code_hash="abc123",
        holdout_hash="h_001", symbol="EURUSD=X", timeframe="15m",
        start_ts="2025-05-01T00:00:00Z", end_ts="2025-06-30T00:00:00Z",
        metrics={"trades": 32, "sharpe": 1.1},
    )
    idx2 = store.record_holdout_eval(
        job_id=jid, lineage_id="lin_1", strategy_ref="strat_a", code_hash="abc123",
        holdout_hash="h_001", symbol="EURUSD=X", timeframe="15m",
        start_ts="2025-05-01T00:00:00Z", end_ts="2025-06-30T00:00:00Z",
        metrics={"trades": 32, "sharpe": 1.2},
    )
    assert idx1 == 1 and idx2 == 2
    assert store.count_holdout_evals("lin_1", "h_001") == 2


def test_mtm_accuracy_size_mult_hand_calculated_and_weekly_overnight_generality():
    # Exact hand-calculated MTM check across 10 daily weekday bars with size_mult=2.0
    times = pd.date_range("2025-01-06", periods=10, freq="B", tz="UTC")
    o = np.full(10, 100.0)
    h = np.full(10, 100.5)
    l = np.full(10, 99.5)
    c = np.full(10, 100.0)
    # Signal bar 1 -> entry bar 2 open=100.0, sl_dist=2.0, size_mult=2.0 -> 1R price move = 2.0, position R scale = 2.0
    # Bar 3: close=101.0 -> +0.5 * 2.0 = +1.0R peak!
    c[3] = 101.0; h[3] = 101.2; l[3] = 100.0
    # Bar 4: low=98.5 (-0.75 * 2.0 = -1.5R), close=99.0 (-0.5 * 2.0 = -1.0R) -> peak (+1.0R) to low (-1.5R) = 2.5R MTM DD!
    l[4] = 98.5; c[4] = 99.0
    # Bar 5: exit_signal[4]=1 -> exits at bar 5 open=100.0 (0.0R closed!)
    df = pd.DataFrame({"time": times, "open": o, "high": h, "low": l, "close": c,
                       "volume": np.full(10, 100.0), "spread": np.zeros(10)})

    class _SizedDip(Strategy):
        key = "sized_dip"
        GATE_POLICY = "agnostic"
        def generate(self, d):
            out = Signals.empty(len(d))
            out.size_mult = np.ones(len(d))
            out.exit_signal = np.zeros(len(d), dtype=np.int8)
            out.direction[1] = 1
            out.risk_dist[1] = 2.0
            out.size_mult[1] = 2.0
            out.exit_signal[4] = 1
            return out

    ctx = BacktestContext(df, "EURUSD=X", _SizedDip(), contract_size=1000.0, bar_minutes=1440)
    res = ctx.run(apply_costs=False)
    assert len(res["trades"]) == 1
    assert res["trades"][0]["r"] == 0.0
    m = summarize(res["trades"], risk=0.01, ctx=ctx)
    # Closed DD is 0.0R, whereas MTM DD MUST be 2.5R (peak +1.0R -> trough -1.5R with size_mult=2.0!)
    assert m["max_dd_r"] == 0.0
    assert abs(m["mtm_max_dd_r"] - 2.5) < 1e-6
    assert abs(m["mtm_max_dd_pct"] - 2.5) < 1e-6

    # Hand-verify MTM Sharpe & Sortino on the exact daily eq_close * risk vector
    eq_r = np.array([0.0, 0.0, 0.0, 1.0, -1.0, 0.0, 0.0, 0.0, 0.0, 0.0]) * 0.01
    s_ret = np.diff(eq_r, prepend=0.0)
    exp_sharpe = round(float(s_ret.mean() / s_ret.std(ddof=1) * np.sqrt(252)), 2)
    down = s_ret[s_ret < 0]
    exp_sortino = round(float(s_ret.mean() / np.sqrt(np.mean(down ** 2)) * np.sqrt(252)), 2)
    assert m["mtm_sharpe"] == exp_sharpe
    assert m["mtm_sortino"] == exp_sortino

    # Weekly W-SUN (Sunday timestamps!) must NOT drop Sunday bars in Sharpe/Sortino
    w_times = pd.date_range("2023-01-01", periods=30, freq="W-SUN", tz="UTC")
    wc = np.linspace(100.0, 130.0, 30) + np.tile([0.0, -0.5, 0.8], 10)
    w_df = pd.DataFrame({
        "time": w_times, "open": wc - 0.1, "high": wc + 0.5, "low": wc - 0.5, "close": wc,
        "volume": np.full(30, 500.0), "spread": np.zeros(30),
    })
    class _WeeklyStrat(Strategy):
        key = "weekly_strat"
        GATE_POLICY = "agnostic"
        def generate(self, d):
            out = Signals.empty(len(d))
            for j in (2, 8, 14, 20):
                out.direction[j] = 1
                out.risk_dist[j] = 1.0
            return out
    w_ctx = BacktestContext(w_df, "EURUSD=X", _WeeklyStrat(), contract_size=100.0, bar_minutes=10080)
    w_res = w_ctx.run(apply_costs=False)
    w_m = summarize(w_res["trades"], ctx=w_ctx)
    assert w_m["sharpe"] != 0.0
    assert w_m["mtm_sharpe"] != 0.0

    # Intraday equity overnight closure (~17.5h daily break) must NOT be dropped as data_gap when allow_session_gaps=True
    eq_days = pd.date_range("2025-01-06", periods=5, freq="B", tz="UTC")
    eq_times = pd.DatetimeIndex([d + pd.Timedelta(hours=h) for d in eq_days for h in range(10, 17)])
    eq_df = pd.DataFrame({
        "time": eq_times, "open": np.full(len(eq_times), 100.0), "high": np.full(len(eq_times), 100.5),
        "low": np.full(len(eq_times), 99.5), "close": np.full(len(eq_times), 100.2),
        "volume": np.full(len(eq_times), 100.0), "spread": np.zeros(len(eq_times)),
    })
    class _EodSignal(Strategy):
        key = "eod_sig"
        GATE_POLICY = "agnostic"
        def generate(self, d):
            out = Signals.empty(len(d))
            out.direction[6] = 1  # last bar of day 1 -> opens day 2 10:00 (18h overnight gap)
            out.risk_dist[6] = 2.0
            return out
    eq_ctx = BacktestContext(eq_df, "SPY", _EodSignal(), contract_size=1.0, bar_minutes=60)
    eq_res = eq_ctx.run(apply_costs=False, allow_session_gaps=True)
    assert eq_res["skipped"]["data_gap"] == 0
    assert len(eq_res["trades"]) == 1
