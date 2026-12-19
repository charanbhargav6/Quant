"""Tiny but REAL harness: synthetic bars + a simple strategy driven through the actual engine / phases."""
import numpy as np, pandas as pd
from backtesting.pipeline.strategies import Strategy, Signals, ParamSpec
from backtesting.pipeline.engine import BacktestContext


def make_bars(n=6000, seed=3, sigma=0.0015, start="2024-01-01"):
    rng = np.random.default_rng(seed)
    # regime-switching drift gives a trend-follower a small genuine edge
    drift = np.repeat(rng.choice([-1, 1], n // 150 + 1) * 0.0004, 150)[:n]
    r = drift + rng.normal(0, sigma, n)
    c = 1.10 * np.exp(np.cumsum(r)); o = np.r_[c[0], c[:-1]]
    wick = np.abs(rng.normal(0, sigma * 0.5, n)) * c
    t = pd.date_range(start, periods=n, freq="1h", tz="UTC")
    return pd.DataFrame({"time": t, "open": o, "high": np.maximum(o, c) + wick, "low": np.minimum(o, c) - wick,
                         "close": c, "volume": 100.0, "spread": np.zeros(n)})


class MACross(Strategy):
    key = "t_macross"; label = "test ma cross"; TIMEFRAME = "1h"; GATE_POLICY = "agnostic"; ALLOW_REVERSAL = True
    PARAMS = (ParamSpec("fast", 10, 5, 20, 5, "int"), ParamSpec("slow", 40, 20, 80, 10, "int"))

    def generate(self, df):
        n = len(df); c = df["close"]
        f = c.ewm(span=int(self.params["fast"]), adjust=False).mean().to_numpy()
        s = c.ewm(span=int(self.params["slow"]), adjust=False).mean().to_numpy()
        up = (f > s) & (np.r_[False, f[:-1] <= s[:-1]]); dn = (f < s) & (np.r_[False, f[:-1] >= s[:-1]])
        sig = Signals.empty(n); sig.direction[:] = np.where(up, 1, np.where(dn, -1, 0)); sig.conf[:] = 100.0
        return sig


class LeakyStrategy(Strategy):
    """Fires on ~1/37 of bars and peeks at the NEXT close: a rare look-ahead bug."""
    key = "t_leaky"; label = "leaky"; TIMEFRAME = "1h"; GATE_POLICY = "agnostic"; PARAMS = ()

    def generate(self, df):
        n = len(df); c = df["close"].to_numpy(); nxt = np.r_[c[1:], np.nan]
        fire = (np.arange(n) % 37 == 0) & (nxt > c)
        sig = Signals.empty(n); sig.direction[:] = np.where(fire, 1, 0); sig.conf[:] = 100.0
        return sig


def make_ctx(bars, strat=None):
    return BacktestContext(bars.reset_index(drop=True), "TESTFX", strat or MACross(), contract_size=None,
                           deposit=10000.0, leverage=100, commission_per_lot=0.0, slippage_frac=0.25,
                           bar_minutes=60, d1_mode="utc")
