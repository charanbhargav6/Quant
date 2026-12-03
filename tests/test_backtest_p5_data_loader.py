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
