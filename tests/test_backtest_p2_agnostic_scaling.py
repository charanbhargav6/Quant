"""P2 unit tests: strategy-agnostic GATE_POLICY, TF-scaled windows, fixed MIN_TRADES, extended risk_dist causality."""
import pathlib
import sys
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtesting.pipeline import settings as S
from backtesting.pipeline.engine import BacktestContext, regime_labels
from backtesting.pipeline.phases import run_monte_carlo, run_wfo, universal_specs
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy, causality_check


class _AgnosticMeanRev(Strategy):
    key = "agnostic_mr"
    GATE_POLICY = "agnostic"
    PARAMS = (ParamSpec("lookback", 10, 5, 25, 5, "int"),)

    def generate(self, df: pd.DataFrame) -> Signals:
        n = len(df)
        out = Signals.empty(n)  # leaves conf=0, grade=0!
        lb = int(self.params["lookback"])
        ma = df["close"].rolling(lb).mean().to_numpy()
        c = df["close"].to_numpy()
        for j in range(lb + 1, n - 5, 12):
            out.direction[j] = 1 if c[j] <= ma[j] else -1
        return out


class _NonCausalRiskDist(Strategy):
    key = "bad_risk_dist"
    GATE_POLICY = "agnostic"

    def generate(self, df: pd.DataFrame) -> Signals:
        n = len(df)
        out = Signals.empty(n)
        fut_vol = df["high"].shift(-2) - df["low"].shift(-2)
        for j in range(30, n - 3, 15):
            out.direction[j] = 1
            out.risk_dist[j] = float(fut_vol.iloc[j]) if pd.notna(fut_vol.iloc[j]) else 0.002
        return out


def _make_df(n: int, freq: str) -> pd.DataFrame:
    rng = np.random.default_rng(101)
    times = pd.date_range("2022-01-01", periods=n, freq=freq, tz="UTC")
    rets = rng.normal(0.0001, 0.005 if freq == "1D" else 0.001, n)
    c = 100.0 * np.exp(np.cumsum(rets))
    o = np.r_[100.0, c[:-1]]
    h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, 0.003, n)))
    l = np.minimum(o, c) * (1 - np.abs(rng.normal(0, 0.003, n)))
    return pd.DataFrame({"time": times, "open": o, "high": h, "low": l, "close": c,
                         "volume": np.full(n, 500.0), "spread": np.full(n, 0.02)})


def test_agnostic_gate_policy_trades_without_dummy_conf_or_grade():
    df = _make_df(1200, "15min")
    ctx = BacktestContext(df, "EURUSD=X", _AgnosticMeanRev(), contract_size=100_000.0)
    assert ctx.base_cfg.use_mtf is False
    assert ctx.base_cfg.use_bias is False
    assert ctx.base_cfg.min_confidence == 0.0
    assert ctx.base_cfg.min_grade_rank == 0

    res = ctx.run()
    assert len(res["trades"]) > 20
    assert res["skipped"]["confidence"] == 0
    assert res["skipped"]["grade"] == 0
    assert res["skipped"]["mtf"] == 0
    assert res["skipped"]["bias"] == 0

    uni_names = [s.name for s in universal_specs(ctx)]
    assert "min_confidence" not in uni_names


def test_daily_timeframe_scales_regime_windows_and_keeps_min_trades_strict():
    d1 = _make_df(400, "1D")
    labs, names = regime_labels(d1, bar_minutes=1440)
    assert len(names) == 4
    # Post-warmup bars must have valid regime labels (not all -1 like old 1920-bar window!)
    assert (labs[40:] >= 0).mean() > 0.90

    # Slow daily strategy generating < MIN_TRADES (30) must stay INCONCLUSIVE (never lower MIN_TRADES!)
    class _SlowDaily(Strategy):
        key = "slow_d1"
        GATE_POLICY = "agnostic"
        def generate(self, df):
            out = Signals.empty(len(df))
            for j in range(30, len(df) - 5, 30):  # ~12 trades
                out.direction[j] = 1
            return out

    ctx = BacktestContext(d1, "EURUSD=X", _SlowDaily(), contract_size=100_000.0, bar_minutes=1440)
    res = ctx.run()
    assert len(res["trades"]) < S.MIN_TRADES
    mc = run_monte_carlo(res["trades"])
    assert mc["status"] == "INCONCLUSIVE"
    assert S.wfo_window_days_for_tf(1440) == (240, 60)
    assert S.wfo_window_days_for_tf(240) == (120, 40)
    assert S.wfo_window_days_for_tf(60) == (90, 30)
    assert S.wfo_window_days_for_tf(15) == (S.WFO["IS_DAYS"], S.WFO["OOS_DAYS"])


def test_causality_guard_detects_non_causal_risk_dist_and_engine_decoupled():
    df = _make_df(400, "1D")
    cz = causality_check(_NonCausalRiskDist(), df, n_samples=15, bar_minutes=1440)
    assert cz["ok"] is False and cz["mismatches"] > 0

    import ast
    src = (ROOT / "backtesting" / "pipeline" / "engine.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported = [
        ast.dump(n) for n in ast.walk(tree)
        if isinstance(n, (ast.Import, ast.ImportFrom)) and "verify_hybrid_backtest" in ast.dump(n)
    ]
    assert imported == []
