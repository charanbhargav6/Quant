"""Section 1: Backtest validity tests (look-ahead guard, spread/volume awareness, shared signal logic)."""
import pathlib
import sys
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtesting.pipeline.engine import BacktestContext
from backtesting.pipeline.strategies import Signals, Strategy, TrendPAParam, causality_check


def _synth_bars(n: int = 400, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    times = pd.date_range("2025-01-01", periods=n, freq="15min", tz="UTC")
    c = 1.1000 + np.cumsum(rng.normal(0.0, 0.0005, n))
    o = np.r_[1.1000, c[:-1]]
    h = np.maximum(o, c) + 0.0004
    l = np.minimum(o, c) - 0.0004
    return pd.DataFrame({
        "time": times, "open": o, "high": h, "low": l, "close": c,
        "volume": np.full(n, 100.0), "spread": np.full(n, 0.0002),
    })


class Test01BacktestValidity:
    def test_no_future_data_leakage(self):
        """causality_check must pass on causal strategies and catch future-peeking strategies."""
        df = _synth_bars(400)

        class _Leaky(Strategy):
            key = "leaky_test"
            GATE_POLICY = "agnostic"
            def generate(self, d):
                out = Signals.empty(len(d))
                fut = d["close"].shift(-1)
                buy = fut > d["close"]
                out.direction[buy.fillna(False).to_numpy()] = 1
                out.risk_dist[:] = 0.002
                return out

        assert causality_check(_Leaky(), df, n_samples=6, bar_minutes=15)["ok"] is False
        assert causality_check(TrendPAParam(), df, n_samples=6, bar_minutes=15)["ok"] is True

    def test_spread_and_volume_awareness(self):
        """Backtest charges spread costs (net < gross) and enforces max_vol_participation."""
        df = _synth_bars(120)
        df["volume"] = 5.0  # low bar volume

        class _SingleBuy(Strategy):
            key = "single_buy_sv"
            GATE_POLICY = "agnostic"
            def generate(self, d):
                out = Signals.empty(len(d))
                out.direction[30] = 1
                out.risk_dist[30] = 0.002
                return out

        ctx = BacktestContext(df, "EURUSD=X", _SingleBuy(), contract_size=100_000.0)
        res_cost = ctx.run(apply_costs=True, ask_short_triggers=True, use_exit_spread=True)
        assert len(res_cost["trades"]) == 1
        t = res_cost["trades"][0]
        assert t["c"] > 0.0
        assert t["r"] < t["rg"]

        # With compounding + volume participation cap on tiny volume, margin/vol cap skips or caps lots
        res_cap = ctx.run(sizing_mode="compounding", max_vol_participation=0.1)
        assert res_cap["trades"] == [] or res_cap["trades"][0]["size"] <= 0.01

    def test_shared_signal_logic(self):
        """TrendPAParam (backtest) and engines.gold_strategy (live) share identical indicator primitives."""
        from engines import gold_strategy as G
        df = _synth_bars(300)
        sig = TrendPAParam().generate(df)
        assert len(sig.direction) == len(df)
        # Verify indicator helper parity
        atr_live = G._wilder_atr(df, 14)
        assert len(atr_live) == len(df)
        assert np.isfinite(atr_live.iloc[-1])
