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
from backtesting.pipeline.strategies import Signals, Strategy, causality_check
from backtesting.strategies_custom.ema_cross_smoke import EmaCrossSmoke
from tests.fixtures.regression_strategies import TrendPAParam, VolBreakoutParam

FIXTURE_PATH = pathlib.Path(__file__).resolve().parent / "fixtures" / "backtest_baseline_snapshot.json"
STRICT_FIXTURE_PATH = pathlib.Path(__file__).resolve().parent / "fixtures" / "backtest_strict_defaults_snapshot.json"

BASELINE_TRADE_KEYS = ("i", "t", "x", "d", "r", "rg", "c", "o", "cf", "g", "rg_", "bars")
STRICT_TRADE_KEYS = ("i", "e", "xb", "t", "x", "d", "r", "rg", "c", "o", "bars", "ep", "xp", "sl", "sl_dist", "mae_r", "mfe_r", "size")
BASELINE_METRIC_KEYS = (
    "trades", "win_rate", "expectancy_r", "expectancy_gross_r", "avg_cost_r",
    "total_r", "profit_factor", "return_pct", "max_dd_r", "max_dd_pct",
    "sharpe", "t_stat", "avg_win_r", "avg_loss_r", "longest_losing_streak", "equity",
)
STRICT_METRIC_KEYS = BASELINE_METRIC_KEYS + (
    "cagr_pct", "calmar", "sortino", "exposure_pct", "avg_bars_held",
    "avg_mae_r", "avg_mfe_r", "mtm_max_dd_r", "mtm_max_dd_pct", "mtm_sharpe", "mtm_sortino",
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


def make_synthetic_d1_df(n_bars: int = 500, seed: int = 20261204) -> pd.DataFrame:
    """Deterministic daily OHLCV+spread series with multi-month trends for agnostic D1 testing."""
    rng = np.random.default_rng(seed)
    times = pd.date_range("2024-01-02", periods=n_bars, freq="B", tz="UTC")
    drift = 0.0025 * np.sin(np.linspace(0, 6 * np.pi, n_bars))
    rets = drift + rng.normal(0.0, 0.004, n_bars)
    close = 1.1000 * np.exp(np.cumsum(rets))
    open_ = np.r_[1.1000, close[:-1] + rng.normal(0.0, 0.0004, n_bars - 1)]
    high = np.maximum(open_, close) + np.abs(rng.normal(0.0, 0.0025, n_bars))
    low = np.minimum(open_, close) - np.abs(rng.normal(0.0, 0.0025, n_bars))
    spread = np.full(n_bars, 0.00010, dtype=float) + rng.uniform(0.0, 0.00004, n_bars)
    return pd.DataFrame({
        "time": times, "open": np.round(open_, 6), "high": np.round(high, 6),
        "low": np.round(low, 6), "close": np.round(close, 6),
        "volume": rng.integers(5000, 25000, n_bars).astype(float),
        "spread": np.round(spread, 6),
    })


class _DailyChannelSnapStrat(Strategy):
    key = "d1_channel_snap"
    GATE_POLICY = "agnostic"
    EXECUTION_RULES = {"max_open": 2}
    EXIT_STOP_LABEL = "channel_exit"

    def generate(self, df: pd.DataFrame) -> Signals:
        nd = len(df)
        out = Signals.empty(nd)
        out.exit_stop_px = np.full(nd, np.nan)
        hi20 = df["high"].rolling(20).max().shift(1)
        lo10 = df["low"].rolling(10).min()
        tr = np.maximum.reduce([
            df["high"] - df["low"],
            (df["high"] - df["close"].shift(1)).abs(),
            (df["low"] - df["close"].shift(1)).abs(),
        ])
        atr20 = pd.Series(tr).ewm(alpha=1 / 20, adjust=False).mean()
        for j in range(25, nd):
            if df["close"].iloc[j] > hi20.iloc[j]:
                out.direction[j] = 1
                out.risk_dist[j] = float(2.0 * atr20.iloc[j])
            out.exit_stop_px[j] = float(lo10.iloc[j])
        return out


def compute_strict_snapshot() -> dict:
    df15 = make_synthetic_15m_df()
    df_d1 = make_synthetic_d1_df()
    cases = [
        ("trend_pa_strict", TrendPAParam(), df15, "EURUSD=X", 15, False),
        ("vol_breakout_strict", VolBreakoutParam(), df15, "EURUSD=X", 15, False),
        ("ema_cross_smoke_strict", EmaCrossSmoke(), df15, "EURUSD=X", 15, True),
        ("d1_channel_strict", _DailyChannelSnapStrat(), df_d1, "EURUSD=X", 1440, False),
    ]
    out = {}
    for name, strat, data_df, sym, bm, run_phases in cases:
        ctx = BacktestContext(data_df, sym, strat, contract_size=100_000.0, deposit=10_000.0, leverage=100, bar_minutes=bm)
        res = ctx.run()
        m = summarize(res["trades"], ctx=ctx)
        tail = min(len(data_df), 3000)
        cz = causality_check(strat, data_df.iloc[-tail:].reset_index(drop=True), n_samples=6, bar_minutes=bm)
        entry = {
            "skipped": res["skipped"],
            "live_parity": res["live_parity"],
            "trades": [{k: t[k] for k in STRICT_TRADE_KEYS} for t in res["trades"]],
            "metrics": {k: m[k] for k in STRICT_METRIC_KEYS},
            "causality": {"ok": cz["ok"], "mismatches": cz["mismatches"]},
        }
        if run_phases and len(res["trades"]) >= 30:
            mc = run_monte_carlo(res["trades"])
            wf = run_wfo(ctx)
            se = run_sensitivity(ctx)
            entry["phases"] = {
                "mc": {"status": mc["status"], "checks": mc["checks"]},
                "wfo": {"status": wf["status"], "checks": wf["checks"], "windows": wf.get("windows", [])},
                "sens": {"status": se["status"], "checks": se["checks"]},
            }
        out[name] = entry
    return out


def test_strict_defaults_pipeline_matches_snapshot():
    assert STRICT_FIXTURE_PATH.exists(), f"Missing strict defaults fixture: {STRICT_FIXTURE_PATH}"
    expected = json.loads(STRICT_FIXTURE_PATH.read_text(encoding="utf-8"))
    actual = compute_strict_snapshot()

    for name, exp_case in expected.items():
        act_case = actual[name]
        assert act_case["skipped"] == exp_case["skipped"], f"{name}: skipped mismatch"
        assert act_case["live_parity"] == exp_case["live_parity"], f"{name}: live_parity mismatch"
        assert act_case["trades"] == exp_case["trades"], f"{name}: strict trade list changed!"
        assert act_case["metrics"] == exp_case["metrics"], f"{name}: strict metrics changed!"
        assert act_case["causality"] == exp_case["causality"], f"{name}: causality mismatch"
        if "phases" in exp_case:
            assert act_case["phases"] == exp_case["phases"], f"{name}: strict phase checks changed!"


if __name__ == "__main__":
    if os.environ.get("CAPTURE_BASELINE") == "1":
        FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
        snap = compute_snapshot()
        FIXTURE_PATH.write_text(json.dumps(snap, indent=2), encoding="utf-8")
        for k, v in snap.items():
            print(f"{k}: trades={v['metrics']['trades']} total_r={v['metrics']['total_r']} phases={'phases' in v}")
    elif os.environ.get("CAPTURE_STRICT") == "1":
        STRICT_FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
        snap = compute_strict_snapshot()
        STRICT_FIXTURE_PATH.write_text(json.dumps(snap, indent=2), encoding="utf-8")
        for k, v in snap.items():
            print(f"{k}: trades={v['metrics']['trades']} total_r={v['metrics']['total_r']} phases={'phases' in v}")
    else:
        test_default_pipeline_matches_baseline_snapshot()
        test_strict_defaults_pipeline_matches_snapshot()
        print("OK")
