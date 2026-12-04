"""P5 unit tests: generic CSV/Parquet loader, dataset SHA-256 versioning, flexible MAX_DAYS, broker D1 rollover."""
import pathlib
import sys
import numpy as np
import pandas as pd
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtesting.pipeline import settings as S
from backtesting.pipeline.data_store import build_bars, compute_dataset_hash, load_ohlcv_file
from backtesting.pipeline.engine import BacktestContext
from backtesting.pipeline.strategies import Signals, Strategy


def test_load_ohlcv_csv_any_timeframe_and_dataset_hash(tmp_path):
    # Create 4 years of daily OHLCV CSV (>730 days!) with non-standard header names
    n = 1000
    days = pd.date_range("2022-01-03", periods=n, freq="B", tz="UTC")
    df_in = pd.DataFrame({
        "datetime": days.strftime("%Y-%m-%d %H:%M:%S"),
        "Open": np.linspace(100.0, 140.0, n),
        "High": np.linspace(101.0, 141.0, n),
        "Low": np.linspace(99.0, 139.0, n),
        "Close": np.linspace(100.5, 140.5, n),
        "tick_volume": np.full(n, 1500.0),
    })
    csv_path = tmp_path / "daily_asset.csv"
    df_in.to_csv(csv_path, index=False)

    bars, q, meta = load_ohlcv_file(csv_path, symbol="SPY", contract_size=1.0)
    assert q["ok"] is True
    assert meta["native_minutes"] == 1440
    assert meta["bar_minutes"] == 1440
    assert len(meta["data_hash"]) == 16
    assert meta["data_hash"] == compute_dataset_hash(bars)
    assert S.MAX_DAYS >= 3650

    # Downsampling (1d -> 1h) must fail cleanly
    with pytest.raises(ValueError, match="downsample"):
        load_ohlcv_file(csv_path, symbol="SPY", target_minutes=60)

    # Upward resampling (1d -> 1w) must work cleanly with W-SUN alignment
    wbars, wq, wmeta = load_ohlcv_file(csv_path, symbol="SPY", target_minutes=10080)
    assert len(wbars) < len(bars) // 3
    assert wq["ok"] is True


def test_broker_d1_rollover_differs_from_utc_d1():
    # Create 1h bars across 5 days where hour 22-23 UTC spikes differently from 00-21 UTC
    t0 = pd.Timestamp("2025-01-06T00:00:00Z")
    times = pd.date_range(t0, periods=120, freq="1h", tz="UTC")
    close = 1.1000 + 0.0005 * np.arange(120)
    df_1h = pd.DataFrame({
        "time": times,
        "open": close - 0.0002,
        "high": close + 0.0004,
        "low": close - 0.0004,
        "close": close,
        "tick_count": np.full(120, 50.0),
        "spread_mean": np.full(120, 0.0001),
        "spread_max": np.full(120, 0.00015),
        "real_volume": np.zeros(120),
    })
    d_utc = build_bars(df_1h, minutes=1440, d1_mode="utc")
    d_brk = build_bars(df_1h, minutes=1440, d1_mode="broker")
    assert len(d_utc) >= 5 and len(d_brk) >= 5
    # Broker server (UTC+2/3) closes daily candle earlier (at 21/22 UTC), changing D1 closes
    assert not np.allclose(d_utc["close"].iloc[:5].to_numpy(), d_brk["close"].iloc[:5].to_numpy())

    class _NoopStrat(Strategy):
        key = "noop_p5"
        GATE_POLICY = "agnostic"
        def generate(self, d):
            return Signals.empty(len(d))

    ctx_brk = BacktestContext(df_1h, "EURUSD=X", _NoopStrat(), contract_size=100_000.0, bar_minutes=60, d1_mode="broker")
    assert len(ctx_brk.htf["1d"]) >= 5


def test_zero_spread_causal_fill_across_timeframes_and_resampling(tmp_path):
    # 1) MT5 D1 export with leading zeros + mid-series zeros + late wider spread (must NOT leak backward!)
    n = 80
    days = pd.date_range("2024-01-02", periods=n, freq="B", tz="UTC")
    sp_pts = np.full(n, 10, dtype=int)
    sp_pts[:15] = 0          # leading zero-spread history
    sp_pts[30:40] = 0        # mid-series zeros
    sp_pts[60:] = 90         # late high-spread regime (must NOT leak back into bar 35!)
    tsv = tmp_path / "EURUSD_D1_ZERO.csv"
    pd.DataFrame({
        "<DATE>": days.strftime("%Y.%m.%d"),
        "<OPEN>": np.full(n, 1.10000), "<HIGH>": np.full(n, 1.10200),
        "<LOW>": np.full(n, 1.09800), "<CLOSE>": np.full(n, 1.10100),
        "<TICKVOL>": np.full(n, 5000), "<VOL>": np.zeros(n, dtype=int),
        "<SPREAD>": sp_pts,
    }).to_csv(tsv, sep="\t", index=False)

    bars_d1, q_d1, meta_d1 = load_ohlcv_file(tsv, symbol="EURUSD=X", contract_size=100_000.0)
    assert q_d1["zero_spread_pct"] == 0.0
    assert meta_d1["zero_spread_filled"]["count"] == 25
    assert meta_d1["zero_spread_filled"]["method"] == "causal_expanding_positive_median"
    assert (bars_d1["spread"] > 0).all()
    # Mid-series zero at index 35 uses causal prior median (0.00010), NOT contaminated by future 90-pt spreads!
    assert np.isclose(bars_d1["spread"].iloc[35], 0.00010, atol=1e-7)
    assert np.isclose(bars_d1["spread"].iloc[0], 0.00010, atol=1e-7)

    # 2) Intraday 15m -> 1h resampling: zero sub-bars must NOT dilute valid sub-bar quotes, and all-zero hours fill cleanly
    t15 = pd.date_range("2025-02-03T00:00:00Z", periods=32, freq="15min", tz="UTC")
    sp15 = np.full(32, 0.00020)
    sp15[0] = 0.0; sp15[1] = 0.0   # half of hour 0 is zero -> hour 0 should still average 0.00020, NOT 0.00010!
    sp15[8:12] = 0.0               # entire hour 2 is zero -> must get filled causally to 0.00020
    df15 = pd.DataFrame({
        "time": t15, "open": np.full(32, 1.10), "high": np.full(32, 1.101),
        "low": np.full(32, 1.099), "close": np.full(32, 1.1005),
        "volume": np.full(32, 100.0), "spread": sp15,
    })
    p15 = tmp_path / "eurusd_15m.csv"
    df15.to_csv(p15, index=False)
    h1_bars, q_h1, _ = load_ohlcv_file(p15, symbol="EURUSD=X", target_minutes=60, contract_size=100_000.0)
    assert q_h1["zero_spread_pct"] == 0.0
    assert np.isclose(h1_bars["spread"].iloc[0], 0.00020, atol=1e-7)
    assert np.isclose(h1_bars["spread"].iloc[2], 0.00020, atol=1e-7)

    # 3) All-zero spread file must refuse to invent a guessed spread
    df_all0 = df15.copy()
    df_all0["spread"] = 0.0
    p0 = tmp_path / "all_zero.csv"
    df_all0.to_csv(p0, index=False)
    b0, q0, m0 = load_ohlcv_file(p0, symbol="EURUSD=X", contract_size=100_000.0)
    assert m0["zero_spread_filled"]["all_zero"] is True
    assert q0["zero_spread_pct"] == 100.0
    assert (b0["spread"] == 0.0).all()
