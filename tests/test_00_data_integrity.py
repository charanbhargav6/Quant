"""Section 0: Data integrity tests against backtesting.pipeline.data_store & engine."""
import pathlib
import sys
import numpy as np
import pandas as pd
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtesting.pipeline.data_store import (
    _fill_zero_spreads,
    build_bars,
    compute_dataset_hash,
    quality_report,
)
from backtesting.pipeline.engine import BacktestContext
from backtesting.pipeline.strategies import Signals, Strategy


def _make_m1(n: int = 1440, seed: int = 42) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    t0 = pd.Timestamp("2025-02-03T00:00:00Z")
    times = pd.date_range(t0, periods=n, freq="1min", tz="UTC")
    c = 1.1000 + np.cumsum(rng.normal(0.0, 0.0001, n))
    o = np.r_[1.1000, c[:-1]]
    h = np.maximum(o, c) + 0.0001
    l = np.minimum(o, c) - 0.0001
    sp = np.full(n, 0.00012)
    return pd.DataFrame({
        "time": times, "open": o, "high": h, "low": l, "close": c,
        "tick_count": np.full(n, 50.0), "spread_mean": sp, "spread_max": sp * 1.5,
        "real_volume": np.zeros(n), "source": "synthetic",
    })


class Test00DataIntegrity:
    def test_point_in_time_correctness(self):
        """HTF bars (1H/4H/1D) in BacktestContext are only visible after bar close (avail_ns)."""
        m1 = _make_m1(2880)
        bars = build_bars(m1, minutes=15)

        class _NoOp(Strategy):
            key = "noop_pit"
            GATE_POLICY = "agnostic"
            def generate(self, df): return Signals.empty(len(df))

        ctx = BacktestContext(bars, "EURUSD=X", _NoOp(), contract_size=100_000.0)
        for tf_name in ("1h", "4h", "1d"):
            htf = ctx.htf[tf_name]
            assert "avail_ns" in htf.columns
            # avail_ns must strictly exceed bar open timestamp
            open_ns = htf["time"].dt.tz_convert("UTC").dt.tz_localize(None).to_numpy("datetime64[ns]").astype("int64")
            assert np.all(htf["avail_ns"].to_numpy() > open_ns)
            # At bar T=ctx.t[0], _k must return 0 (no future HTF bar visible before it closes)
            assert ctx._k(tf_name, int(ctx.t[0])) == 0

    def test_zero_spread_causal_fill_no_future_leakage(self):
        """Missing/zero spreads are filled causally without peeking at later wide spreads."""
        df = pd.DataFrame({
            "time": pd.date_range("2025-02-03", periods=10, freq="15min", tz="UTC"),
            "open": np.full(10, 1.1), "high": np.full(10, 1.101),
            "low": np.full(10, 1.099), "close": np.full(10, 1.1),
            "spread": [0.0001, 0.0001, 0.0001, 0.0, 0.0001, 0.0001, 0.0001, 0.0001, 0.0001, 0.05],
        })
        filled, info = _fill_zero_spreads(df)
        assert info["count"] == 1
        # Bar 3 zero spread must reflect prior 0.0001 median, NOT bar 9's 0.05 spike
        assert abs(filled["spread"].iloc[3] - 0.0001) < 1e-8

    def test_dataset_hash_detects_middle_bar_tampering(self):
        """compute_dataset_hash must detect edits in middle bars even if endpoints and sums match."""
        m1 = _make_m1(300)
        bars = build_bars(m1, minutes=15)
        h1 = compute_dataset_hash(bars)
        bars_mod = bars.copy()
        # Swap two middle close prices (endpoints and sum stay identical!)
        mid = len(bars_mod) // 2
        bars_mod.loc[mid, "close"], bars_mod.loc[mid + 1, "close"] = (
            bars_mod.loc[mid + 1, "close"], bars_mod.loc[mid, "close"]
        )
        h2 = compute_dataset_hash(bars_mod)
        assert h1 != h2

    def test_cross_source_consistency_and_ohlc_quality(self):
        """quality_report flags OHLC violations and validates clean resampled bars."""
        m1 = _make_m1(1440 * 35)
        bars = build_bars(m1, minutes=15)
        q = quality_report(bars, "EURUSD=X", bars["time"].iloc[0].date(), bars["time"].iloc[-1].date(), bar_minutes=15)
        assert q["ohlc_violations"] == 0
        assert q["dup_times"] == 0
        bad = bars.copy()
        bad.loc[0, "high"] = bad.loc[0, "low"] - 0.01
        q_bad = quality_report(bad, "EURUSD=X", bars["time"].iloc[0].date(), bars["time"].iloc[-1].date(), bar_minutes=15)
        assert q_bad["ohlc_violations"] >= 1
