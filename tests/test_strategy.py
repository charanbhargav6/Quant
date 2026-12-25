import numpy as np
import pandas as pd
import pytest


def _trending_ohlcv(n: int = 4200, freq: str = "15min", seed: int = 31) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    times = pd.date_range("2024-01-01", periods=n, freq=freq, tz="UTC")
    drift = np.where((np.arange(n) // 160) % 2 == 0, 0.0005, -0.0003)
    rets = drift + rng.normal(0.0, 0.0012, n)
    close = 1.10 * np.exp(np.cumsum(rets))
    op = np.r_[1.10, close[:-1]]
    hi = np.maximum(op, close) + np.abs(rng.normal(0.0, 0.0004, n))
    lo = np.minimum(op, close) - np.abs(rng.normal(0.0, 0.0004, n))
    return pd.DataFrame({
        "time": times,
        "open": op,
        "high": hi,
        "low": lo,
        "close": close,
        "volume": rng.uniform(150.0, 900.0, n),
        "spread": np.full(n, 0.00012),
    })


def _make_ma_strategy():
    from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy

    class _SimpleMAStrat(Strategy):
        key = "test_ma_val"
        TIMEFRAME = "1h"
        GATE_POLICY = "agnostic"
        ALLOW_REVERSAL = True
        PARAMS = (
            ParamSpec("fast", 8, 4, 16, 4, "int"),
            ParamSpec("slow", 24, 16, 40, 8, "int"),
        )

        def generate(self, df):
            c = df["close"]
            f = c.ewm(span=int(self.params["fast"]), adjust=False).mean().to_numpy()
            s = c.ewm(span=int(self.params["slow"]), adjust=False).mean().to_numpy()
            up = (f > s) & (np.r_[False, f[:-1] <= s[:-1]])
            dn = (f < s) & (np.r_[False, f[:-1] >= s[:-1]])
            sig = Signals.empty(len(df))
            sig.direction[:] = np.where(up, 1, np.where(dn, -1, 0))
            sig.risk_dist[:] = np.maximum(c.to_numpy() * 0.003, 1e-4)
            sig.tp_dist = sig.risk_dist * 2.0
            sig.conf[:] = 70.0
            return sig

    return _SimpleMAStrat()


class TestStrategyValidation:
    def test_walk_forward_out_of_sample(self):
        """run_wfo evaluates non-overlapping out-of-sample windows across historical bars."""
        from backtesting.pipeline.engine import BacktestContext
        from backtesting.pipeline.phases import run_wfo

        df = _trending_ohlcv(n=6000, freq="1h", seed=7)
        strat = _make_ma_strategy()
        ctx = BacktestContext(df, "EURUSD=X", strat, contract_size=100_000.0, bar_minutes=60)
        wfo = run_wfo(ctx)
        assert isinstance(wfo, dict)
        assert len(wfo.get("windows") or []) >= 3
        assert "metrics" in wfo and "oos" in wfo["metrics"]
        assert "wfe" in wfo["metrics"]

    def test_overfitting_sensitivity(self):
        """run_sensitivity perturbs ParamSpecs over STEPS and reports stability classification."""
        from backtesting.pipeline.engine import BacktestContext
        from backtesting.pipeline.phases import run_sensitivity

        df = _trending_ohlcv(n=2500, freq="1h", seed=13)
        strat = _make_ma_strategy()
        ctx = BacktestContext(df, "EURUSD=X", strat, contract_size=100_000.0, bar_minutes=60)
        sens = run_sensitivity(ctx)
        assert isinstance(sens, dict)
        param_names = {p["param"] for p in sens.get("params") or []}
        assert {"fast", "slow"}.issubset(param_names)
        assert "joint_positive_share" in sens.get("metrics", {})

    def test_monte_carlo_drawdown(self):
        """run_monte_carlo computes bootstrap drawdown percentiles and bounded ruin probability."""
        from backtesting.pipeline.phases import run_monte_carlo

        rng = np.random.default_rng(19)
        r_vals = rng.choice([-1.0, 1.8], size=120, p=[0.45, 0.55])
        trades = [{"r": float(r), "rg": float(r) + 0.05, "c": 0.05, "t": i * 3600 * 10**9, "x": (i + 1) * 3600 * 10**9} for i, r in enumerate(r_vals)]
        mc = run_monte_carlo(trades)
        assert isinstance(mc, dict)
        iid = mc["metrics"]["iid"]
        assert iid["dd_p95"] >= iid["dd_p50"] >= 0.0
        assert 0.0 <= iid["p_ruin"] <= 1.0

    def test_slippage_transaction_cost(self):
        """3x cost multiplier degrades net expectancy and total return on identical trade entries."""
        from backtesting.pipeline.engine import BacktestContext, summarize

        df = _trending_ohlcv(n=1200, freq="1h", seed=23)
        strat = _make_ma_strategy()
        ctx_base = BacktestContext(df, "EURUSD=X", strat, contract_size=100_000.0, bar_minutes=60)
        res_1x = ctx_base.run(apply_costs=True, cost_mult=1.0)
        res_3x = ctx_base.run(apply_costs=True, cost_mult=3.0)
        assert len(res_1x["trades"]) > 5
        assert len(res_1x["trades"]) == len(res_3x["trades"])
        s1 = summarize(res_1x["trades"], ctx_base.deposit)
        s3 = summarize(res_3x["trades"], ctx_base.deposit)
        assert s3["expectancy_r"] < s1["expectancy_r"] and s3["return_pct"] < s1["return_pct"]

    def test_market_regime(self):
        """RegimeClassifier.detect_regime_rules distinguishes trending up, trending down, and sideways markets."""
        from ml.regime_classifier import RegimeClassifier

        clf = RegimeClassifier()
        n = 240
        times = pd.date_range("2025-01-01", periods=n, freq="1h", tz="UTC")

        def _mk(close):
            op = np.r_[close[0], close[:-1]]
            return pd.DataFrame({
                "time": times,
                "open": op,
                "high": np.maximum(op, close) * 1.0005,
                "low": np.minimum(op, close) * 0.9995,
                "close": close,
            })

        up_close = 100.0 * np.exp(np.linspace(0.0, 0.25, n))
        dn_close = 100.0 * np.exp(np.linspace(0.0, -0.25, n))
        flat_close = np.full(n, 100.0)

        assert clf.detect_regime_rules(_mk(up_close)) == "TRENDING_UP"
        assert clf.detect_regime_rules(_mk(dn_close)) == "TRENDING_DOWN"
        assert clf.detect_regime_rules(_mk(flat_close)) == "RANGING"
