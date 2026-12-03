"""
P0 Baseline Regression Test Suite for backtesting.pipeline
==========================================================
Verifies that under default settings, existing strategies produce BIT-IDENTICAL
trade lists and metrics before and after every engine upgrade commit.
"""
import json
import os
import pathlib
import sys
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtesting.pipeline.engine import BacktestContext, summarize
from backtesting.pipeline.phases import run_monte_carlo, run_sensitivity, run_wfo
from backtesting.pipeline.strategies import TrendPAParam, VolBreakoutParam, causality_check
from backtesting.strategies_custom.ema_cross_smoke import EmaCrossSmoke

FIXTURE_PATH = pathlib.Path(__file__).resolve().parent / "fixtures" / "backtest_baseline_snapshot.json"

BASELINE_TRADE_KEYS = ("i", "t", "x", "d", "r", "rg", "c", "o", "cf", "g", "rg_", "bars")
BASELINE_METRIC_KEYS = (
    "trades", "win_rate", "expectancy_r", "expectancy_gross_r", "avg_cost_r",
    "total_r", "profit_factor", "return_pct", "max_dd_r", "max_dd_pct",
    "sharpe", "t_stat", "avg_win_r", "avg_loss_r", "longest_losing_streak", "equity",
)


def make_synthetic_15m_df(n_bars: int = 12000, seed: int = 20261203) -> pd.DataFrame:
    """Deterministic 15m OHLCV+spread series spanning ~125 days with trends & regimes."""
    rng = np.random.default_rng(seed)
    t0 = pd.Timestamp("2025-01-01T00:00:00Z")
    times = pd.date_range(t0, periods=n_bars, freq="15min", tz="UTC")

    # Piecewise drifting + oscillatory log-returns so trends, pullbacks, and breakouts occur
    phase = np.linspace(0, 14 * np.pi, n_bars)
    regime_vol = np.where((np.arange(n_bars) // 600) % 2 == 0, 0.0007, 0.0014)
    drift = 0.00022 * np.sin(phase)
    rets = drift + rng.normal(0.0, regime_vol)
    close = 1.1000 * np.exp(np.cumsum(rets))

    open_ = np.empty(n_bars, dtype=float)
    open_[0] = 1.1000
    open_[1:] = close[:-1] + rng.normal(0.0, 0.00008, size=n_bars - 1)
    wick_hi = np.abs(rng.normal(0.0, regime_vol * close * 0.7))
    wick_lo = np.abs(rng.normal(0.0, regime_vol * close * 0.7))
    high = np.maximum(open_, close) + wick_hi
    low = np.minimum(open_, close) - wick_lo
    volume = rng.integers(80, 600, size=n_bars).astype(float)
    spread = np.full(n_bars, 0.00014, dtype=float) + rng.uniform(0.0, 0.00005, size=n_bars)

    return pd.DataFrame({
        "time": times,
        "open": np.round(open_, 6),
        "high": np.round(high, 6),
        "low": np.round(low, 6),
        "close": np.round(close, 6),
        "volume": volume,
        "spread": np.round(spread, 6),
    })


def _extract_baseline_trades(trades):
    return [{k: t[k] for k in BASELINE_TRADE_KEYS} for t in trades]


def _extract_baseline_metrics(m):
    return {k: m[k] for k in BASELINE_METRIC_KEYS}


def compute_snapshot() -> dict:
    df = make_synthetic_15m_df()
    cases = [
        ("trend_pa", TrendPAParam(), "EURUSD=X", False),
        ("vol_breakout", VolBreakoutParam(), "EURUSD=X", False),
        ("ema_cross_smoke", EmaCrossSmoke(), "EURUSD=X", True),
    ]
    out = {}
    for name, strat, sym, run_phases in cases:
        ctx = BacktestContext(df, sym, strat, contract_size=100_000.0, deposit=10_000.0, leverage=100)
        ctx.base_cfg = ctx.config(allow_session_gaps=False, ask_short_triggers=False, use_exit_spread=False)
        res = ctx.run()
        m = summarize(res["trades"])
        cz = causality_check(strat, df.iloc[-3000:].reset_index(drop=True), n_samples=6)
        entry = {
            "skipped": res["skipped"],
            "trades": _extract_baseline_trades(res["trades"]),
            "metrics": _extract_baseline_metrics(m),
            "causality": {"ok": cz["ok"], "mismatches": cz["mismatches"]},
        }
        if run_phases and len(res["trades"]) >= 30:
            mc = run_monte_carlo(res["trades"])
            wf = run_wfo(ctx, clip_is_exits=False, purge_bars=0, embargo_bars=0)
            se = run_sensitivity(ctx)
            entry["phases"] = {
                "mc": {"status": mc["status"], "checks": mc["checks"]},
                "wfo": {"status": wf["status"], "checks": wf["checks"], "windows": wf.get("windows", [])},
                "sens": {"status": se["status"], "checks": se["checks"]},
            }
        out[name] = entry
    return out


def test_default_pipeline_matches_baseline_snapshot():
    assert FIXTURE_PATH.exists(), f"Missing baseline fixture: {FIXTURE_PATH}"
    expected = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    actual = compute_snapshot()

    for name, exp_case in expected.items():
        act_case = actual[name]
        assert act_case["skipped"] == exp_case["skipped"], f"{name}: skipped mismatch"
        assert act_case["trades"] == exp_case["trades"], f"{name}: trade list changed under defaults!"
        assert act_case["metrics"] == exp_case["metrics"], f"{name}: metrics changed under defaults!"
        assert act_case["causality"] == exp_case["causality"], f"{name}: causality mismatch"
        if "phases" in exp_case:
            assert act_case["phases"] == exp_case["phases"], f"{name}: phase checks changed under defaults!"


if __name__ == "__main__":
    if os.environ.get("CAPTURE_BASELINE") == "1":
        FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
        snap = compute_snapshot()
        FIXTURE_PATH.write_text(json.dumps(snap, indent=2), encoding="utf-8")
        for k, v in snap.items():
            print(f"{k}: trades={v['metrics']['trades']} total_r={v['metrics']['total_r']} phases={'phases' in v}")
    else:
        test_default_pipeline_matches_baseline_snapshot()
        print("OK")
