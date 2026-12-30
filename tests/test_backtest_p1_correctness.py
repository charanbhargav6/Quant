"""P1 unit tests: contract_size validation, HTF quality_report, weekend gaps, WFO purge/exit clipping."""
from datetime import date, timedelta
import pathlib
import sys
import numpy as np
import pandas as pd
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtesting.pipeline.data_store import quality_report
from backtesting.pipeline.engine import BacktestContext
from backtesting.pipeline.phases import run_wfo
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy


class _DummyBoundaryStrategy(Strategy):
    key = "dummy_boundary"
    GATE_POLICY = "agnostic"
    PARAMS = (ParamSpec("period", 5, 3, 10, 1, "int"),)

    def generate(self, df: pd.DataFrame) -> Signals:
        n = len(df)
        out = Signals.empty(n)
        # Emit a signal every ~25 bars inside warmup-cleared range
        for j in range(50, n - 5, 25):
            out.direction[j] = 1
            out.conf[j] = 80.0
            out.grade[j] = 3
            out.risk_dist[j] = 0.0020
        return out


def _flat_bars(n: int = 12000, freq: str = "15min", weekend_gap: bool = False) -> pd.DataFrame:
    t0 = pd.Timestamp("2025-01-01T00:00:00Z")
    times = pd.date_range(t0, periods=n, freq=freq, tz="UTC")
    df = pd.DataFrame({
        "time": times,
        "open": np.full(n, 1.1000),
        "high": np.full(n, 1.1005),
        "low": np.full(n, 1.0995),
        "close": np.full(n, 1.1000),
        "volume": np.full(n, 100.0),
        "spread": np.full(n, 0.0001),
    })
    if weekend_gap:
        # Remove Saturday + Sunday up to Sun 21:00 UTC (classic FX weekend closure)
        keep = ~((df["time"].dt.dayofweek == 5) | ((df["time"].dt.dayofweek == 6) & (df["time"].dt.hour < 21)))
        df = df[keep].reset_index(drop=True)
    return df


def test_missing_contract_size_with_nonzero_commission_fails_loudly():
    df = _flat_bars(600)
    with pytest.raises(ValueError, match="contract_size"):
        BacktestContext(df, "EURUSD=X", _DummyBoundaryStrategy(), contract_size=None, commission_per_lot=7.0)
    with pytest.raises(ValueError, match="contract_size"):
        BacktestContext(df, "EURUSD=X", _DummyBoundaryStrategy(), contract_size=0, commission_per_lot=7.0)
    # Zero commission still allowed and marks missing flag for explicit warning
    ctx = BacktestContext(df, "EURUSD=X", _DummyBoundaryStrategy(), contract_size=None, commission_per_lot=0.0)
    assert ctx.contract_size_missing is True


def test_quality_report_supports_higher_timeframes():
    start, end = date(2025, 1, 1), date(2025, 6, 30)
    # 1D FX bars (~130 bars across 180 calendar days — previously always failed len(bars) > 600)
    days = pd.date_range(start, end, freq="B", tz="UTC")
    d1 = pd.DataFrame({
        "time": days, "open": 1.1, "high": 1.11, "low": 1.09, "close": 1.105,
        "volume": 1000.0, "spread": 0.00015, "real_volume": 0.0,
    })
    q_d1 = quality_report(d1, "EURUSD=X", start, end, bar_minutes=1440)
    assert q_d1["ok"] is True and q_d1["coverage"] == 1.0

    # 1W FX bars (~26 bars)
    weeks = pd.date_range(start, end, freq="W-MON", tz="UTC")
    w1 = pd.DataFrame({
        "time": weeks, "open": 1.1, "high": 1.12, "low": 1.08, "close": 1.11,
        "volume": 5000.0, "spread": 0.0002, "real_volume": 0.0,
    })
    q_w1 = quality_report(w1, "EURUSD=X", start, end, bar_minutes=10080)
    assert q_w1["ok"] is True and q_w1["coverage"] >= 0.95

    # 4H FX bars (~130 * 4 = 520 bars)
    h4_idx = pd.date_range(start, end, freq="4h", tz="UTC")
    h4_idx = h4_idx[h4_idx.dayofweek < 5]
    h4 = pd.DataFrame({
        "time": h4_idx, "open": 1.1, "high": 1.105, "low": 1.095, "close": 1.101,
        "volume": 300.0, "spread": 0.00015, "real_volume": 0.0,
    })
    q_h4 = quality_report(h4, "EURUSD=X", start, end, bar_minutes=240)
    assert q_h4["ok"] is True and q_h4["coverage"] == 1.0


def test_weekend_gap_allowed_when_opted_in():
    df = _flat_bars(2000, freq="15min", weekend_gap=True)

    class _FridayLastBar(Strategy):
        key = "fri_last"
        def generate(self, d):
            out = Signals.empty(len(d))
            for idx in range(1, len(d) - 1):
                if (d["time"].iloc[idx + 1] - d["time"].iloc[idx]) > pd.Timedelta(hours=24):
                    out.direction[idx] = 1
                    out.conf[idx] = 80.0
                    out.grade[idx] = 3
                    out.risk_dist[idx] = 0.002
            return out

    ctx = BacktestContext(df, "EURUSD=X", _FridayLastBar(), contract_size=100_000.0)
    res_legacy = ctx.run(allow_session_gaps=False, use_mtf=False, use_bias=False)
    assert res_legacy["skipped"]["data_gap"] > 0
    assert len(res_legacy["trades"]) == 0

    res_ok = ctx.run(allow_session_gaps=True, use_mtf=False, use_bias=False)
    assert res_ok["skipped"]["data_gap"] == 0
    assert len(res_ok["trades"]) > 0


def test_wfo_exit_clipping_and_purge_prevent_oos_bar_leakage():
    df = _flat_bars(10000, freq="15min")
    # Put an artificial +100R rally right at bar 7000; any IS run ending at bar 6995 must NOT see it!
    class _LateSignal(Strategy):
        key = "late_sig"
        def generate(self, d):
            out = Signals.empty(len(d))
            # Single entry at bar 6980 -> e=6981, still open across bar 7000 if not clipped
            out.direction[6980] = 1
            out.conf[6980] = 90.0
            out.grade[6980] = 3
            out.risk_dist[6980] = 0.0020
            return out

    df_poison = df.copy()
    df_poison.loc[7000:, ["open", "high", "low", "close"]] = 1.2500
    ctx_clean = BacktestContext(df, "EURUSD=X", _LateSignal(), contract_size=100_000.0)
    ctx_poison = BacktestContext(df_poison, "EURUSD=X", _LateSignal(), contract_size=100_000.0)

    # Without exit_end, IS ending at 6995 leaks OOS price spike at bar 7000
    r_leak = ctx_poison.run(start=0, end=6995, use_mtf=False, use_bias=False)
    assert r_leak["trades"][0]["rg"] > 1.0

    # With exit_end=6995, IS sees zero difference between clean and poisoned OOS data
    r_clean = ctx_clean.run(start=0, end=6995, exit_end=6995, use_mtf=False, use_bias=False)
    r_strict = ctx_poison.run(start=0, end=6995, exit_end=6995, use_mtf=False, use_bias=False)
    assert r_strict["trades"] == r_clean["trades"]

    # Also test run_wfo with purge/embargo/clip_is_exits parameters directly (with enough bars for >=3 windows)
    df_wfo = _flat_bars(13000, freq="15min")
    ctx_dummy = BacktestContext(df_wfo, "EURUSD=X", _DummyBoundaryStrategy(), contract_size=100_000.0)
    wf_strict = run_wfo(ctx_dummy, clip_is_exits=True, purge_bars=10, embargo_bars=10)
    assert len(wf_strict["windows"]) >= 3
    assert wf_strict["status"] == "FAIL"
