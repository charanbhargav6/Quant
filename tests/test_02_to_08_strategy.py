"""Sections 2-8: Strategy validation tests (OOS, WFO, sensitivity/DSR, MC, cost stress, regimes, drawdown)."""
import pathlib
import sys
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtesting.pipeline import phases as P, settings as S
from backtesting.pipeline.engine import BacktestContext, SimConfig, summarize
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy
from backtesting.strategies_custom.ema_cross_smoke import EmaCrossSmoke


def _trending_bars(n: int = 4500, seed: int = 101) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    times = pd.date_range("2025-01-01", periods=n, freq="15min", tz="UTC")
    drift = 0.00025 * np.sin(np.linspace(0, 8 * np.pi, n))
    rets = drift + rng.normal(0.0, 0.0007, n)
    c = 1.1000 * np.exp(np.cumsum(rets))
    o = np.r_[1.1000, c[:-1]]
    h = np.maximum(o, c) + np.abs(rng.normal(0.0, 0.0004, n))
    l = np.minimum(o, c) - np.abs(rng.normal(0.0, 0.0004, n))
    return pd.DataFrame({
        "time": times, "open": o, "high": h, "low": l, "close": c,
        "volume": np.full(n, 200.0), "spread": np.full(n, 0.0001),
    })


class TestStrategyArchitecture:
    def test_02_out_of_sample(self):
        """IS vs OOS split produces independent trade lists with zero bar overlap."""
        df = _trending_bars(3000)
        split = int(len(df) * 0.7)
        strat = EmaCrossSmoke()
        ctx_is = BacktestContext(df.iloc[:split].reset_index(drop=True), "EURUSD=X", strat, contract_size=100_000.0)
        ctx_oos = BacktestContext(df.iloc[split:].reset_index(drop=True), "EURUSD=X", strat, contract_size=100_000.0)
        r_is = ctx_is.run()
        r_oos = ctx_oos.run()
        assert len(r_is["trades"]) > 0 and len(r_oos["trades"]) > 0
        assert max(t["x"] for t in r_is["trades"]) < min(t["t"] for t in r_oos["trades"])

    def test_03_walk_forward(self):
        """run_wfo evaluates rolling IS->OOS windows with purge/embargo and returns structured checks."""
        df = _trending_bars(13000)
        ctx = BacktestContext(df, "EURUSD=X", EmaCrossSmoke(), contract_size=100_000.0)
        wf = P.run_wfo(ctx, clip_is_exits=True, purge_bars=5, embargo_bars=5)
        assert wf["status"] == "PASS"
        assert len(wf["windows"]) >= 3

    def test_04_overfitting_sensitivity(self):
        """Sensitivity classifies parameters and DSR penalizes higher trial counts."""
        df = _trending_bars(6000)
        ctx = BacktestContext(df, "EURUSD=X", EmaCrossSmoke(), contract_size=100_000.0)
        se = P.run_sensitivity(ctx)
        assert se["status"] in ("PASS", "FAIL")
        assert len(se.get("params", [])) == 5
        rets = [t["r"] for t in ctx.run()["trades"]]
        dsr_1 = P.compute_deflated_sharpe(rets, n_trials=1)["dsr"]
        dsr_500 = P.compute_deflated_sharpe(rets, n_trials=500, var_sharpe_trials=0.05)["dsr"]
        assert dsr_1 >= dsr_500

    def test_05_monte_carlo(self):
        """run_monte_carlo executes 5000 IID + block bootstraps and evaluates ruin/DD checks."""
        trades = [{"r": 0.4 if i % 2 == 0 else -0.2, "rg": 0.45 if i % 2 == 0 else -0.15, "c": 0.05} for i in range(40)]
        mc = P.run_monte_carlo(trades)
        assert mc["status"] == "PASS"
        assert mc["metrics"]["iid"]["dd_p95"] >= mc["metrics"]["iid"]["dd_p50"]

    def test_06_slippage_transaction_cost(self):
        """Higher cost_mult strictly reduces net expectancy while leaving gross expectancy unchanged."""
        df = _trending_bars(2000)
        ctx = BacktestContext(df, "EURUSD=X", EmaCrossSmoke(), contract_size=100_000.0)
        m1 = summarize(ctx.run(cost_mult=1.0)["trades"])
        m3 = summarize(ctx.run(cost_mult=3.0)["trades"])
        assert m1["trades"] > 0
        assert m1["expectancy_gross_r"] == m3["expectancy_gross_r"]
        assert m3["expectancy_r"] < m1["expectancy_r"]

    def test_07_market_regime(self):
        """Regime labels segment bars into 4 regimes after warm-up and MTM stats compute drawdown."""
        df = _trending_bars(3000)
        ctx = BacktestContext(df, "EURUSD=X", EmaCrossSmoke(), contract_size=100_000.0)
        res = ctx.run()
        m = summarize(res["trades"], ctx=ctx)
        assert set(ctx.regime_names) == {"range/low-vol", "range/high-vol", "trend/low-vol", "trend/high-vol"}
        assert m["mtm_max_dd_pct"] is not None and m["mtm_max_dd_pct"] >= 0.0

    def test_08_drawdown_risk(self):
        """Quote-currency conversion in BacktestContext scales USDJPY lots & PnL accurately (~1/price)."""
        df = _trending_bars(200)
        df[["open", "high", "low", "close"]] = df[["open", "high", "low", "close"]] * 140.0  # ~154.0 USDJPY
        df["spread"] = 0.02

        class _JpyBuy(Strategy):
            key = "jpy_buy"
            GATE_POLICY = "agnostic"
            def generate(self, d):
                out = Signals.empty(len(d))
                out.direction[30] = 1
                out.risk_dist[30] = 0.50  # 50 pips = 0.50 JPY
                return out

        ctx = BacktestContext(df, "USDJPY=X", _JpyBuy(), contract_size=100_000.0, deposit=10_000.0)
        res = ctx.run(sizing_mode="compounding")
        assert len(res["trades"]) == 1
        # At 1% risk ($100), sl_dist=0.50 JPY, USDJPY~154 -> 1 lot * 0.50 JPY / 154 = ~$324/lot -> lots ~ 0.31 (not 0.002!)
        assert 0.10 <= res["trades"][0]["size"] <= 0.60
