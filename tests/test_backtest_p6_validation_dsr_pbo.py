"""P6 unit tests: DSR multiple-testing deflation, CSCV PBO, Trial Registry integration, single-use holdout isolation."""
import json
import pathlib
import sys
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtesting.pipeline import phases as P, runner, settings as S, store


def test_deflated_sharpe_penalizes_trial_count_and_non_normality():
    rng = np.random.default_rng(42)
    rets = rng.normal(0.55, 1.0, size=120)
    d1 = P.compute_deflated_sharpe(rets, n_trials=1)
    d50 = P.compute_deflated_sharpe(rets, n_trials=50, var_sharpe_trials=0.05)
    d2000 = P.compute_deflated_sharpe(rets, n_trials=2000, var_sharpe_trials=0.05)
    assert d1["dsr"] > d50["dsr"] > d2000["dsr"]
    assert d2000["sr_star"] > d50["sr_star"] > 0.0


def test_cscv_pbo_distinguishes_true_alpha_from_overfit_noise():
    rng = np.random.default_rng(7)
    T = 160
    # True alpha case: col 0 is consistently strong positive; cols 1..5 are zero-mean noise
    M_good = rng.normal(0.0, 1.0, size=(T, 6))
    M_good[:, 0] = rng.normal(0.5, 0.4, size=T)
    res_good = P.compute_pbo_cscv(M_good)
    assert res_good["pbo"] is not None and res_good["pbo"] == 0.0

    # Zero-alpha noise matrix with multiple noise configs has non-zero / elevated PBO
    M_noise = rng.normal(0.0, 1.0, size=(T, 20))
    res_noise = P.compute_pbo_cscv(M_noise)
    assert res_noise["pbo"] is not None and res_noise["pbo"] > 0.2


def test_single_use_holdout_audit_and_taint_detection(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "DB_PATH", tmp_path / "bt_p6.db")
    monkeypatch.setattr(S, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(S, "HOLDOUT_MAX_EVALS", 1)
    monkeypatch.setattr(S, "COUNCIL_ON_PHASE_FAILURE", False)
    monkeypatch.setattr(runner.notify, "send_telegram", lambda *a, **k: True)

    # Generate ~187 days of 15m data (70% IS = ~131d -> >=3 WFO windows & >30 IS / >20 OOS trades)
    n = 18000
    rng = np.random.default_rng(2026)
    times = pd.date_range("2025-01-01", periods=n, freq="15min", tz="UTC")
    rets = 0.00022 * np.sin(np.linspace(0, 14 * np.pi, n)) + rng.normal(0.0, 0.0008, n)
    c = 1.10 * np.exp(np.cumsum(rets))
    o = np.r_[1.10, c[:-1]]
    h = np.maximum(o, c) + np.abs(rng.normal(0, 0.0004, n))
    l = np.minimum(o, c) - np.abs(rng.normal(0, 0.0004, n))
    csv_path = tmp_path / "eurusd_15m.csv"
    pd.DataFrame({"time": times, "open": o, "high": h, "low": l, "close": c,
                  "volume": np.full(n, 200.0), "spread": np.full(n, 0.0001)}).to_csv(csv_path, index=False)

    opts = {
        "data_path": str(csv_path), "timeframe": "15m", "contract_size": 100_000.0,
        "holdout_isolate": True, "is_pct": 70.0, "cache_only": True,
    }
    jid1 = store.create_job("custom:ema_cross_smoke", "EURUSD=X", 150, opts, name="Smoke P6", lineage_id="lin_p6")
    runner.run_job(jid1)
    j1 = store.get_job(jid1)
    snap1 = store.read_snapshot(jid1)
    assert j1["summary"]["holdout_tainted"] is False
    assert snap1["phases"]["backtest"]["detail"]["is_oos"]["holdout_audit"]["eval_index"] == 1
    assert j1["summary"]["dsr"] is not None
    assert (tmp_path / "runs" / jid1 / "trades.json").exists()
    assert (tmp_path / "runs" / jid1 / "provenance.json").exists()
    assert store.count_trials("lin_p6") >= 2

    # Second run peeking at the exact same holdout window for the same lineage MUST flag tainted holdout
    jid2 = store.create_job("custom:ema_cross_smoke", "EURUSD=X", 150, opts, name="Smoke P6", lineage_id="lin_p6")
    runner.run_job(jid2)
    j2 = store.get_job(jid2)
    snap2 = store.read_snapshot(jid2)
    assert j2["summary"]["holdout_tainted"] is True
    assert snap2["phases"]["backtest"]["detail"]["is_oos"]["holdout_audit"]["eval_index"] == 2
    assert "HOLDOUT" in (j2["verdict"] or "") or snap2["phases"]["backtest"]["detail"]["is_oos"]["holdout_audit"]["tainted"]
