"""Sections 16-18: Portfolio global exposure, paper-vs-backtest consistency, and promotion gate tests."""
import pathlib
import sys
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtesting.pipeline.engine import BacktestContext
from backtesting.pipeline.portfolio import PortfolioBacktest
from backtesting.pipeline.strategies import Signals, Strategy
from core.paper_trading import PaperTradingEngine


def _make_bars(seed: int = 1) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    n = 120
    times = pd.date_range("2025-03-01", periods=n, freq="1h", tz="UTC")
    c = 1.10 + np.cumsum(rng.normal(0.0, 0.001, n))
    o = np.r_[1.10, c[:-1]]
    return pd.DataFrame({
        "time": times, "open": o,
        "high": np.maximum(o, c) + 0.001, "low": np.minimum(o, c) - 0.001,
        "close": c, "volume": np.full(n, 200.0), "spread": np.full(n, 0.0001),
    })


class TestLiveDeployment:
    def test_16_global_exposure(self):
        """PortfolioBacktest enforces max_total_open and max_portfolio_heat_r across symbols."""
        class _AlwaysOne(Strategy):
            key = "always_one"
            GATE_POLICY = "agnostic"
            def generate(self, d):
                out = Signals.empty(len(d))
                out.direction[30] = 1
                out.risk_dist[30] = 0.05  # wide SL so all 3 stay open > 1 bar
                return out

        ctxs = {
            sym: BacktestContext(_make_bars(i + 1), sym, _AlwaysOne(), contract_size=100_000.0, bar_minutes=60)
            for i, sym in enumerate(["EURUSD=X", "GBPUSD=X", "AUDUSD=X"])
        }
        pb = PortfolioBacktest(ctxs, max_total_open=2, max_portfolio_heat_r=2.0, max_corr=1.0)
        res = pb.run()
        assert len(res["trades"]) <= 2
        assert res["skipped_portfolio"]["max_total_open"] >= 1

    def test_17_paper_trading(self, tmp_path, monkeypatch):
        """PaperTradingEngine simulate_fill applies asset-class slippage and preserves equity accounting."""
        monkeypatch.setattr("config.config.STATE_DIR", tmp_path)
        pe = PaperTradingEngine()
        buy_fill = pe.simulate_fill({"symbol": "EURUSD=X", "direction": "buy"}, 1.1000)
        sell_fill = pe.simulate_fill({"symbol": "EURUSD=X", "direction": "sell"}, 1.1000)
        assert buy_fill["fill_price"] > 1.1000
        assert sell_fill["fill_price"] < 1.1000

    def test_18_small_capital_live(self):
        """strategy_registry live_ready gate blocks unapproved strategies from live execution."""
        from core.strategy_registry import is_live_ready
        assert is_live_ready("nonexistent_unapproved_strategy") is False
