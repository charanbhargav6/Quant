"""Verification for defaults ON, MT5 point-spread CSV loader, and Turtle D1 intrabar channel exits."""
import pathlib
import sys
import numpy as np
import pandas as pd
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtesting.pipeline import runner, settings as S
from backtesting.pipeline.data_store import load_ohlcv_file
from backtesting.pipeline.engine import BacktestContext, summarize
from backtesting.pipeline.strategies import Signals, Strategy, causality_check


def test_strict_defaults_enabled_and_council_unbundled(monkeypatch):
    import importlib
    monkeypatch.delenv("BT_COUNCIL_ON_PHASE_FAILURE", raising=False)
    monkeypatch.delenv("BT_WFO_CLIP_IS_EXITS", raising=False)
    monkeypatch.delenv("BT_HOLDOUT_ISOLATE", raising=False)
    monkeypatch.delenv("BT_ENABLE_DSR_PBO_GATES", raising=False)
    importlib.reload(S)
    assert S.ALLOW_SESSION_GAPS is True
    assert S.WFO["CLIP_IS_EXITS"] is True
    assert S.WFO["PURGE_BARS"] >= 5
    assert S.WFO["EMBARGO_BARS"] >= 5
    assert S.HOLDOUT_ISOLATE is True
    assert S.ENABLE_DSR_PBO_GATES is True
    assert S.ASK_SHORT_TRIGGERS is True
    assert S.USE_EXIT_SPREAD is True
    assert S.COUNCIL_ON_PHASE_FAILURE is False


def test_mt5_export_points_spread_conversion_and_sanity_guard(tmp_path):
    n = 120
    days = pd.date_range("2025-01-02", periods=n, freq="B", tz="UTC")
    rng = np.random.default_rng(11)
    c = np.round(1.10000 + np.cumsum(rng.normal(0.0, 0.002, n)), 5)
    o = np.round(np.r_[1.10000, c[:-1]], 5)
    h = np.round(np.maximum(o, c) + 0.0015, 5)
    l = np.round(np.minimum(o, c) - 0.0015, 5)
    tsv_path = tmp_path / "EURUSD_D1_MT5.csv"
    df_mt5 = pd.DataFrame({
        "<DATE>": days.strftime("%Y.%m.%d"),
        "<OPEN>": o, "<HIGH>": h, "<LOW>": l, "<CLOSE>": c,
        "<TICKVOL>": np.full(n, 25000),
        "<VOL>": np.zeros(n, dtype=int),
        "<SPREAD>": np.where(np.arange(n) % 2 == 0, 11, 7),  # MT5 integer points!
    })
    df_mt5.to_csv(tsv_path, sep="\t", index=False)

    bars, q, meta = load_ohlcv_file(tsv_path, symbol="EURUSD=X", contract_size=100_000.0)
    assert q["ok"] is True
    assert "points" in (meta.get("spread_conversion") or "")
    # 11 points on 5-digit EURUSD == 0.00011, 7 points == 0.00007
    assert np.isclose(bars["spread"].iloc[0], 0.00011, atol=1e-7)
    assert np.isclose(bars["spread"].iloc[1], 0.00007, atol=1e-7)

    # Passing raw huge spread directly to BacktestContext must raise ValueError loudly, NOT silently skip trades!
    bad_bars = bars.copy()
    bad_bars["spread"] = 11.0
    class _Dummy(Strategy):
        key = "dummy_sp"
        GATE_POLICY = "agnostic"
        def generate(self, d): return Signals.empty(len(d))
    with pytest.raises(ValueError, match="MT5 points"):
        BacktestContext(bad_bars, "EURUSD=X", _Dummy(), contract_size=100_000.0, bar_minutes=1440)


def test_turtle_d1_intrabar_channel_exit_and_labeling():
    # Build 400 daily bars with strong multi-month trend legs > 20 bars long!
    n = 400
    times = pd.date_range("2024-01-01", periods=n, freq="B", tz="UTC")
    # Smooth trend leg up (bars 40..130 = 90 bars!) then pullback triggering 10-day low channel exit at known level
    c = np.full(n, 1.10000)
    c[40:130] = 1.10000 + np.linspace(0.0, 0.18000, 90)
    c[130:170] = 1.28000 - np.linspace(0.0, 0.08000, 40)
    c[170:260] = 1.20000 + np.linspace(0.0, 0.14000, 90)
    c[260:] = 1.34000 - np.linspace(0.0, 0.10000, n - 260)
    o = np.r_[1.10000, c[:-1]]
    h = np.maximum(o, c) + 0.0010
    l = np.minimum(o, c) - 0.0010
    df = pd.DataFrame({
        "time": times, "open": o, "high": h, "low": l, "close": c,
        "volume": np.full(n, 10000.0), "spread": np.full(n, 0.00008),
    })

    class _TurtleD1(Strategy):
        key = "turtle_d1_test"
        GATE_POLICY = "agnostic"
        EXIT_STOP_LABEL = "channel_exit"

        def generate(self, d):
            nd = len(d)
            out = Signals.empty(nd)
            out.exit_stop_px = np.full(nd, np.nan)
            hi20 = d["high"].rolling(20).max().shift(1)
            lo10 = d["low"].rolling(10).min()  # known at bar j close, active for bar j+1!
            tr = np.maximum.reduce([
                d["high"] - d["low"],
                (d["high"] - d["close"].shift(1)).abs(),
                (d["low"] - d["close"].shift(1)).abs(),
            ])
            n_atr = pd.Series(tr).ewm(alpha=1 / 20, adjust=False).mean()
            for j in range(25, nd):
                if d["close"].iloc[j] > hi20.iloc[j]:
                    out.direction[j] = 1
                    out.risk_dist[j] = float(2.0 * n_atr.iloc[j])
                out.exit_stop_px[j] = float(lo10.iloc[j])
            return out

    strat = _TurtleD1()
    cz = causality_check(strat, df, n_samples=15, bar_minutes=1440)
    assert cz["ok"] is True

    ctx = BacktestContext(df, "EURUSD=X", strat, contract_size=100_000.0, bar_minutes=1440)
    res = ctx.run()
    trs = res["trades"]
    assert len(trs) >= 2
    # Must hold > 20 daily bars cleanly (no premature 20-bar intraday timeout!) and exit via channel_exit intrabar!
    assert any(t["bars"] > 25 for t in trs)
    assert any(t["o"] == "channel_exit" for t in trs)
    assert sum(1 for t in trs if t["o"] == "timeout") == 0

    ch_trade = next(t for t in trs if t["o"] == "channel_exit")
    sig = ctx.signals()
    expected_level = round(float(sig.exit_stop_px[int(ch_trade["xb"]) - 1]), 6)
    # Filled intrabar at channel level (or worse gap open), NOT blindly next day open
    assert abs(ch_trade["xp"] - expected_level) <= 0.0025

    diag = runner._diagnostics(ctx, res, summarize(trs, ctx=ctx))
    assert diag["exit_mix"].get("channel_exit", 0) >= 1
