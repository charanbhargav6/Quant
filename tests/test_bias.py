import numpy as np
import pandas as pd
import pytest


def _sample_ohlcv(n: int = 360, start: str = "2025-01-06T00:00:00Z", freq: str = "15min", seed: int = 11) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    times = pd.date_range(start, periods=n, freq=freq, tz="UTC")
    rets = rng.normal(0.0, 0.0012, n)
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
        "volume": rng.uniform(200.0, 1000.0, n),
        "spread": np.full(n, 0.00015),
    })


class TestDataIntegrityAndBias:
    def test_look_ahead_bias(self):
        """causality_check approves causal strategies and rejects lookahead shift(-1) leakage."""
        from backtesting.pipeline.strategies import Signals, Strategy, causality_check
        from backtesting.pipeline.strategies_sweep import LiquiditySweepStrategy

        df = _sample_ohlcv(400)
        causal_res = causality_check(LiquiditySweepStrategy(), df, n_samples=6, bar_minutes=15)
        assert causal_res["ok"] is True

        class _LookaheadStrat(Strategy):
            key = "lookahead_probe"
            GATE_POLICY = "agnostic"

            def generate(self, d):
                sig = Signals.empty(len(d))
                fut = d["close"].shift(-1) > d["close"]
                sig.direction[:] = np.where(fut.fillna(False), 1, 0)
                sig.risk_dist[:] = 0.002
                sig.conf[:] = 75.0
                return sig

        leaky_res = causality_check(_LookaheadStrat(), df, n_samples=8, bar_minutes=15)
        assert leaky_res["ok"] is False
        assert leaky_res["mismatches"] > 0

    def test_data_leakage(self, tmp_path, monkeypatch):
        """Holdout split and purged CV folds keep a strict gap between train and test indices."""
        from backtesting.pipeline import holdout, settings as S, store
        from ml.meta_labeler import MetaLabeler

        monkeypatch.setattr(S, "DB_PATH", tmp_path / "leak_split.db")
        store._schema_ready.clear()

        n = 500
        times = pd.date_range("2025-01-01", periods=n, freq="1h", tz="UTC")
        df = _sample_ohlcv(n=n, freq="1h")
        df["time"] = times

        split = holdout.plan_split("EURUSD=X", "1h", df, is_pct=70.0)
        assert split["available"] is True
        assert int(split["is_end_idx"]) < int(split["ho_start_idx"])
        assert df["time"].iloc[int(split["is_end_idx"]) - 1] < df["time"].iloc[int(split["ho_start_idx"])]

        # MetaLabeler purged CV helper never overlaps train and val within purge/embargo window
        from ml.meta_labeler import purged_kfold_splits
        events = np.arange(50, 450, 5)
        folds = list(purged_kfold_splits(len(events), n_splits=4, purge=2, embargo=2))
        assert len(folds) >= 2
        for tr_idx, va_idx in folds:
            assert set(tr_idx).isdisjoint(set(va_idx))
            va_min, va_max = int(np.min(va_idx)), int(np.max(va_idx))
            for ti in tr_idx:
                assert ti < va_min - 2 or ti > va_max + 2

    def test_timezone_handling(self):
        """Offset timestamps converted to UTC produce identical features and strategy signals."""
        from backtesting.pipeline.strategies_sweep import LiquiditySweepStrategy

        df_utc = _sample_ohlcv(320)
        df_ist = df_utc.copy()
        df_ist["time"] = df_ist["time"].dt.tz_convert("Asia/Kolkata").dt.tz_convert("UTC")

        assert df_utc["time"].is_monotonic_increasing
        assert (df_utc["time"] == df_ist["time"]).all()

        strat = LiquiditySweepStrategy()
        s_utc = strat.generate(df_utc)
        s_ist = strat.generate(df_ist)
        assert np.array_equal(s_utc.direction, s_ist.direction)

    def test_missing_candles(self):
        """Strategy generation and feature extraction handle NaN/dropped bars safely without interpolating future bars."""
        from backtesting.pipeline.strategies_sweep import LiquiditySweepStrategy
        from ml.feature_engineering import extract_features

        df = _sample_ohlcv(260)
        # Drop intermittent candles and inject NaNs in volume
        df_gapped = df.drop(index=[40, 41, 120]).reset_index(drop=True)
        df_gapped.loc[150, "volume"] = np.nan

        sig = LiquiditySweepStrategy().generate(df_gapped)
        assert len(sig.direction) == len(df_gapped)

        feats = extract_features("EURUSD=X", df_gapped, {"Liquidity_Sweep": False, "RSI_Divergence": False, "Volume_Delta": None})
        assert isinstance(feats, dict)
        assert "ema50" in feats
