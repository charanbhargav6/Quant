"""Tests for causal structure, causal LiquiditySweep & MeanReversion, and strategy-driven live parity."""
import json
import pathlib
import sys
from unittest.mock import patch

import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backtesting.pipeline.strategies import CANDIDATE_ADAPTERS, Signals, Strategy, causality_check, list_backtestable, resolve
from backtesting.pipeline.strategies_sweep import LiquiditySweepStrategy
from core.risk_agent import RiskAgent
from core.trading_loop import TradingLoop


def _synthetic_5m(n: int = 420) -> pd.DataFrame:
    rng = np.random.default_rng(7)
    times = pd.date_range("2025-05-01T00:00:00Z", periods=n, freq="5min", tz="UTC")
    rets = rng.normal(0.0, 0.4, n)
    close = 2650.0 + np.cumsum(rets)
    op = np.r_[2650.0, close[:-1]]
    hi = np.maximum(op, close) + rng.uniform(0.1, 0.8, n)
    lo = np.minimum(op, close) - rng.uniform(0.1, 0.8, n)
    return pd.DataFrame({
        "time": times, "open": op, "high": hi, "low": lo,
        "close": close, "volume": rng.uniform(500, 1500, n),
        "spread": np.full(n, 0.2),
    })


def test_custom_strategies_and_pivots_are_causal():
    custom_py = ROOT / "backtesting" / "strategies_custom" / "custom_4c5a65eb.py"
    if custom_py.exists():
        df_1h = _synthetic_5m(360)
        df_1h["time"] = pd.date_range("2025-05-01T00:00:00Z", periods=360, freq="1h", tz="UTC")
        strat_custom, _ = resolve("custom:custom_4c5a65eb", "XAUUSD=X")
        cz_custom = causality_check(strat_custom, df_1h, n_samples=6, bar_minutes=60)
        assert cz_custom["ok"], f"Custom strategy causality mismatch: {cz_custom['details']}"

    df_5m = _synthetic_5m(360)
    strat_ls = LiquiditySweepStrategy()
    t_cut = 240
    sig_full = strat_ls.generate(df_5m)
    sig_pref = strat_ls.generate(df_5m.iloc[:t_cut].reset_index(drop=True))
    assert np.array_equal(sig_full.direction[:t_cut], sig_pref.direction)


def test_liquidity_sweep_passes_causality_check_and_is_only_builtin_strategy():
    df = _synthetic_5m(500)
    res_sweep = causality_check(LiquiditySweepStrategy(), df, n_samples=10, bar_minutes=5)
    assert res_sweep["ok"], f"Sweep causality mismatch: {res_sweep['details']}"
    assert CANDIDATE_ADAPTERS == {"liquidity_sweep"}
    refs = {x.get("ref") for x in list_backtestable()}
    assert "adapter:liquidity_sweep" in refs
    assert not (refs & {"adapter:vol_breakout", "adapter:hybrid", "adapter:structure", "adapter:mean_reversion", "custom:ema_cross_smoke"})


def test_trading_loop_follows_custom_strategy_rules_without_hardcoded_tp_or_rr(tmp_path, monkeypatch):
    """Custom strategy specifying timeframe='5m', rr=1.1 (no forced 1.5 gate), custom SL/TP, and agnostic gates
    must NOT be overridden by hardcoded 15m / bias_engine / 2R ASSET_PARAMS / DynamicTPEngine."""
    df_5m = _synthetic_5m(120)
    df_5m["time"] = pd.date_range(end=pd.Timestamp.now(tz="UTC"), periods=120, freq="5min")

    class _CustomAgnosticRR11(Strategy):
        key = "custom_agnostic_rr11"
        TIMEFRAME = "5m"
        GATE_POLICY = "agnostic"
        PARTIAL_STAGES = []
        EXECUTION_RULES = {"min_rr": 1.0, "use_bias": False, "use_mtf": False, "use_legacy_gates": False}

        def generate(self, df):
            out = Signals.empty(len(df))
            out.tp_dist = np.full(len(df), np.nan)
            out.direction[-1] = 1
            out.risk_dist[-1] = 2.0
            out.tp_dist[-1] = 2.2   # 1.1:1 R:R — would have failed hardcoded min_rr=1.5!
            out.conf[-1] = 35.0      # below hardcoded 40%/50% gate — allowed for agnostic strategy!
            return out

    loop = TradingLoop()
    strat_def = {
        "id": "custom_test_1",
        "name": "Custom 5M RR 1.1",
        "instruments": ["XAUUSD=X"],
        "timeframe": "5m",
        "risk_per_trade": 0.75,
        "enabled": True,
        "live_ready": True,
    }
    captured = {}

    def _fake_exec(validated, current_price):
        captured["validated"] = dict(validated)
        return {"status": "paper_filled", "trade_id": "T_CUST"}

    monkeypatch.setattr("core.strategy_registry.get_strategies_for_symbol", lambda s, only_active=True: [strat_def])
    monkeypatch.setattr("core.strategy_registry.get_strategy_for_symbol", lambda s, only_active=True: strat_def)
    monkeypatch.setattr("core.strategy_registry.is_live_ready", lambda sid: True)
    monkeypatch.setattr("core.trading_loop._get_ohlcv_with_ws_fallback", lambda sym, tf, lim: df_5m if tf == "5m" else df_5m)
    monkeypatch.setattr("backtesting.pipeline.strategies.resolve", lambda ref, sym=None: (_CustomAgnosticRR11(), {}))
    monkeypatch.setattr("core.position_tracker.positions.has_open_position", lambda s, strategy_id=None: False)
    monkeypatch.setattr("core.position_tracker.positions.count", lambda strategy_id=None: 0)
    monkeypatch.setattr("risk.portfolio_risk_engine.get_portfolio_risk", lambda: type("P", (), {"can_add_position": lambda *a, **k: (True, "OK")})())
    monkeypatch.setattr(loop, "_get_current_equity", lambda: 10000.0)
    monkeypatch.setattr(loop, "_get_live_quote_and_spread", lambda s, e, d: (float(df_5m["close"].iloc[-1]), 0.1))
    monkeypatch.setattr(loop, "_execute", _fake_exec)
    monkeypatch.setattr(loop, "_log_signal", lambda *a, **k: None)

    res = loop._analyse_and_execute("XAUUSD=X", "London")
    assert res and res["executed"] is True
    v = captured["validated"]
    assert v["timeframe"] == "5m"
    assert v["partial_stages"] == []
    assert v["manage_dynamic_tp"] is False
    assert abs(v["rr_ratio"] - 1.1) < 0.05
    assert abs(v["risk_pct"] - 0.75) < 1e-6


def test_trading_loop_runs_multiple_strategies_on_same_symbol(monkeypatch):
    """If 2 strategies share XAUUSD=X and only Strat A holds a position, Strat B must still execute."""
    df_15m = _synthetic_5m(120)
    df_15m["time"] = pd.date_range(end=pd.Timestamp.now(tz="UTC"), periods=120, freq="15min")

    class _StratB(Strategy):
        key = "strat_b"
        TIMEFRAME = "15m"
        GATE_POLICY = "agnostic"
        def generate(self, df):
            out = Signals.empty(len(df))
            out.tp_dist = np.full(len(df), np.nan)
            out.direction[-1] = -1
            out.risk_dist[-1] = 3.0
            out.tp_dist[-1] = 6.0
            return out

    s_a = {"id": "strat_a", "name": "Strat A", "instruments": ["XAUUSD=X"], "timeframe": "5m", "enabled": True, "live_ready": True}
    s_b = {"id": "strat_b", "name": "Strat B", "instruments": ["XAUUSD=X"], "timeframe": "15m", "max_positions": 2, "enabled": True, "live_ready": True}

    fired = []
    loop = TradingLoop()
    monkeypatch.setattr("core.strategy_registry.get_strategies_for_symbol", lambda s, only_active=True: [s_a, s_b])
    monkeypatch.setattr("core.strategy_registry.is_live_ready", lambda sid: True)
    monkeypatch.setattr("core.trading_loop._get_ohlcv_with_ws_fallback", lambda sym, tf, lim: df_15m)
    monkeypatch.setattr("backtesting.pipeline.strategies.resolve", lambda ref, sym=None: (_StratB(), {}))
    # Simulate Strat A already has a position on XAUUSD=X, Strat B does not
    monkeypatch.setattr("core.position_tracker.positions.has_open_position", lambda s, strategy_id=None: strategy_id == "strat_a")
    monkeypatch.setattr("core.position_tracker.positions.count", lambda strategy_id=None: 1 if strategy_id == "strat_a" else 0)
    monkeypatch.setattr("risk.portfolio_risk_engine.get_portfolio_risk", lambda: type("P", (), {"can_add_position": lambda *a, **k: (True, "OK")})())
    monkeypatch.setattr(loop, "_get_current_equity", lambda: 10000.0)
    monkeypatch.setattr(loop, "_get_live_quote_and_spread", lambda s, e, d: (float(df_15m["close"].iloc[-1]), 0.1))
    monkeypatch.setattr(loop, "_execute", lambda v, px: fired.append(v["strategy_id"]) or {"status": "paper_filled", "trade_id": "TB"})
    monkeypatch.setattr(loop, "_log_signal", lambda *a, **k: None)

    res = loop._analyse_and_execute("XAUUSD=X", "London")
    assert res and res["executed"] is True
    assert fired == ["strat_b"]


def test_risk_agent_freshness_and_drift_gate():
    ra = RiskAgent()
    now_t = pd.Timestamp.now(tz="UTC")
    stale_t = now_t - pd.Timedelta(seconds=1200)

    ok_stale, reason_stale, _ = ra.check_bar_freshness_and_drift(
        bar_time=stale_t, ref_price=2650.0, live_price=2650.1,
        direction="buy", sl_price=2648.0, tp_price=2654.0,
        max_bar_age_s=600, max_entry_drift_r=0.35, min_rr=1.5,
    )
    assert not ok_stale and "stale" in reason_stale.lower()

    ok_drift, reason_drift, _ = ra.check_bar_freshness_and_drift(
        bar_time=now_t, ref_price=2650.0, live_price=2651.2,
        direction="buy", sl_price=2648.0, tp_price=2654.0,
        max_bar_age_s=600, max_entry_drift_r=0.35, min_rr=1.5,
    )
    assert not ok_drift and "drifted" in reason_drift.lower()
