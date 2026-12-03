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
